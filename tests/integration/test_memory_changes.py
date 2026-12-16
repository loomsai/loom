"""memory.changes and the period of memory.history, against a live Loom + ClickHouse.

Rows are written straight into `loom.memory` with the version stamp the test picks, as
the past-time read tests write them, so a window's bounds fall where the test puts
them. Each test names the defect that fails it.
"""

from __future__ import annotations

import math
import os
import statistics
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit
from tests.integration.test_past_time_get import (
    AGENT,
    _get,
    _ledger_row,
    _ledger_version,
    _now,
    _post,
    _put,
    _put_history_only,
    _register,
    _stamp,
    _wire,
    admin,  # noqa: F401 — the fixture of an org admin's client, used by name
)

pytestmark = pytest.mark.usefixtures("ch_target_required")

KINDS = ("added", "revised", "retired", "deleted", "restored")
# The keys a stress run changes: 2,000 unless the environment sizes it. The namespace
# holds two and a half times as many, with ten versions each.
STRESS_KEYS = int(os.environ.get("LOOM_PAST_TIME_KEYS") or 2_000)
NAMESPACE_KEYS = STRESS_KEYS * 5 // 2
# The budget of one page of 500, at p95.
PAGE_BUDGET_S = 1.5


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "changes")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=120,
    ) as c:
        yield c


async def _call(client: httpx.AsyncClient, me: dict[str, str], **fields: Any) -> httpx.Response:
    body = {"org": me["org"], "namespace": me["namespace"], **_wire(fields)}
    return await past_rate_limit(lambda: client.post("/v1/memory.changes", json=body))


async def _changes(client: httpx.AsyncClient, me: dict[str, str], **fields: Any) -> dict[str, Any]:
    r = await _call(client, me, **fields)
    assert r.status_code == 200, r.text
    out = dict(r.json())
    assert (out["next_cursor"] is not None) == out["truncated"], out
    assert set(out["counts"]) == set(KINDS), out["counts"]
    return out


async def _every_page(
    client: httpx.AsyncClient, me: dict[str, str], **fields: Any
) -> list[dict[str, Any]]:
    """Every page of one read, following `next_cursor`."""
    pages: list[dict[str, Any]] = []
    cursor = None
    for _ in range(400):
        pages.append(await _changes(client, me, **fields, **({"cursor": cursor} if cursor else {})))
        cursor = pages[-1]["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("the cursor never ended")


def _kinds(out: dict[str, Any]) -> dict[str, str]:
    return {c["memory_key"]: c["kind"] for c in out["changes"]}


def _zero(**counts: int) -> dict[str, int]:
    return {**dict.fromkeys(KINDS, 0), **counts}


def _delete(ch: Any, me: dict[str, str], key: str, at: datetime, **fields: Any) -> int:
    return _put(ch, me, key, "", at, tombstoned_at=at, status="tombstoned", **fields)


async def _history(client: httpx.AsyncClient, me: dict[str, str], key: str, **fields: Any) -> Any:
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": key}
    r = await past_rate_limit(
        lambda: client.post("/v1/memory.history", json={**body, **_wire(fields)})
    )
    assert r.status_code == 200, r.text
    return r.json()


def _seed_each_kind(ch: Any, me: dict[str, str], t0: datetime, tw: datetime) -> dict[str, str]:
    """One key for each way a key changes between a time after `t0` and a time after
    `tw`, and the kind of each."""
    later = tw + timedelta(minutes=1)
    _put(ch, me, "added", "first text", tw)
    _put(ch, me, "added-proposed", "a proposal", tw, status="proposed")
    _put(ch, me, "revised-text", "old text", t0)
    _put(ch, me, "revised-text", "new text", tw, created_at=t0)
    _put(ch, me, "revised-state", "same text", t0)
    _put(ch, me, "revised-state", "same text", tw, created_at=t0, status="conflicted")
    held = _put(ch, me, "retired", "retired text", t0)
    # A judged retirement: stamped one above the version it retires, dated by `invalid_at`.
    _put(
        ch, me, "retired", "retired text", t0, version=held + 1, status="superseded", invalid_at=tw
    )
    _put(ch, me, "deleted", "deleted text", t0)
    _delete(ch, me, "deleted", tw, created_at=t0)
    _put(ch, me, "deleted-inside", "written and deleted", tw)
    _delete(ch, me, "deleted-inside", later, created_at=tw)
    _put(ch, me, "restored", "before the delete", t0 - timedelta(hours=1))
    _delete(ch, me, "restored", t0, created_at=t0 - timedelta(hours=1))
    _put(ch, me, "restored", "written again", tw)
    _put(ch, me, "restored-inside", "held", t0)
    _delete(ch, me, "restored-inside", tw, created_at=t0)
    _put(ch, me, "restored-inside", "held again", later)
    # A key retired before the window and deleted inside it: the delete carries the
    # retirement's `invalid_at` forward, as every later write of a retired key does.
    retired_at = t0 + timedelta(hours=1)
    was = _put(ch, me, "deleted-retired", "retired, then deleted", t0)
    _put(
        ch,
        me,
        "deleted-retired",
        "retired, then deleted",
        t0,
        version=was + 1,
        status="superseded",
        invalid_at=retired_at,
    )
    _delete(ch, me, "deleted-retired", tw, created_at=t0, invalid_at=retired_at)
    return {
        "deleted-retired": "deleted",
        "added": "added",
        "added-proposed": "added",
        "revised-text": "revised",
        "revised-state": "revised",
        "retired": "retired",
        "deleted": "deleted",
        "deleted-inside": "deleted",
        "restored": "restored",
        "restored-inside": "restored",
    }


async def test_changes_each_kind(client, me, ch_client) -> None:
    """One key for each kind. Fails on a wrong kind, a missing key, a count that is not
    the page's, a judged retirement dated by its stamp, a delete dated by a retirement
    it carried forward from before the window, or any text in the answer."""
    from server.memory.api.models_temporal import MemoryChange

    now = _now()
    t0, since, tw, until = (now - timedelta(hours=h) for h in (12, 10, 5, 1))
    expected = _seed_each_kind(ch_client, me, t0, tw)
    r = await _call(client, me, since=since, until=until)
    assert r.status_code == 200, r.text
    out = r.json()
    assert _kinds(out) == expected
    assert out["counts"] == _zero(added=2, revised=2, retired=1, deleted=3, restored=2)
    assert [c["memory_key"] for c in out["changes"]] == sorted(expected)
    assert (out["truncated"], out["next_cursor"]) == (False, None)
    assert out["coverage"]["complete"] and out["coverage"]["clock"] == "record"
    assert out["coverage"]["kinds"] == [
        {"kind": "memory", "level": "exact", "retained_from": None, "reason": None}
    ]
    assert out["coverage"]["todays"] == ["access"]
    by_key = {c["memory_key"]: c for c in out["changes"]}
    for text in (
        "first text",
        "a proposal",
        "old text",
        "new text",
        "same text",
        "retired text",
        "deleted text",
        "written and deleted",
        "before the delete",
        "written again",
        "held again",
        "retired, then deleted",
    ):
        assert text not in r.text, text
    for change in out["changes"]:
        assert set(change) == set(MemoryChange.model_fields)
        assert change["version_after_text"] == str(change["version_after"])
        assert (change["actor"], change["source_class"]) == ("human:first-writer", "asserted")
    assert by_key["revised-text"]["text_changed"] is True
    assert by_key["revised-state"]["text_changed"] is False
    assert by_key["revised-text"]["version_before"] == _stamp(t0)
    assert by_key["revised-text"]["version_before_text"] == str(_stamp(t0))
    assert by_key["revised-text"]["versions_in_window"] == 1
    assert by_key["restored-inside"]["versions_in_window"] == 2
    assert by_key["added"]["version_before"] is None and by_key["added"]["recorded_before"] is None
    assert by_key["deleted-inside"]["version_before"] is None
    retired = by_key["retired"]
    assert datetime.fromisoformat(retired["changed_at"]) == tw
    assert datetime.fromisoformat(retired["recorded_after"]) < since
    added = by_key["added"]
    assert added["changed_at"] == added["recorded_after"]
    assert datetime.fromisoformat(added["recorded_after"]) == tw
    # The delete of a key retired before the window is dated by the delete, inside the
    # window, and the history names the retirement on the revision that recorded it.
    carried = by_key["deleted-retired"]
    assert carried["changed_at"] == carried["recorded_after"]
    assert since < datetime.fromisoformat(carried["changed_at"]) <= until
    delete, retirement, first = (await _history(client, me, "deleted-retired"))["rows"]
    assert delete["tombstoned_at"] is not None and delete["retired_at"] is None
    assert datetime.fromisoformat(retirement["retired_at"]) == t0 + timedelta(hours=1)
    assert first["retired_at"] is None
    # A window that ends before the retirement's own time does not list it.
    earlier = await _changes(client, me, since=since, until=tw - timedelta(seconds=1))
    assert _kinds(earlier) == {}


async def test_unchanged_and_expired_only_keys_are_not_listed(client, me, ch_client) -> None:
    """A key with no write in the window is not listed, also when its expiry or the end
    of its validity passes inside it, and neither is a key written after the window:
    the answer is an empty list, zero counts and a complete coverage."""
    now = _now()
    t0, since, tw, until = (now - timedelta(hours=h) for h in (12, 10, 5, 1))
    _put(ch_client, me, "unchanged", "held throughout", t0)
    _put(ch_client, me, "expired", "expires in the window", t0, expires_at=tw)
    _put(ch_client, me, "ended", "its validity ends in the window", t0, valid_to=tw)
    _put(ch_client, me, "later", "written after the window", now - timedelta(minutes=30))
    out = await _changes(client, me, since=since, until=until)
    assert out["changes"] == [] and out["counts"] == _zero()
    assert out["coverage"]["complete"] and out["coverage"]["gaps"] == []
    # The bounds are exclusive below and inclusive above, to the microsecond.
    at = await _changes(client, me, since=t0, until=until)
    assert _kinds(at) == {}
    just_before = await _changes(client, me, since=t0 - timedelta(microseconds=1), until=t0)
    assert _kinds(just_before) == {"unchanged": "added", "expired": "added", "ended": "added"}


async def test_bounds_are_refused(client, me) -> None:
    """A bound in the future is 422 KNOWN_AS_OF_IN_FUTURE, and an `until` at or before
    `since` is 422 VALIDATION_FAILED."""
    now = _now()
    ahead = await _call(client, me, since=now + timedelta(hours=1))
    assert ahead.status_code == 422 and ahead.json()["detail"]["code"] == "KNOWN_AS_OF_IN_FUTURE"
    ahead = await _call(client, me, since=now - timedelta(hours=1), until=now + timedelta(hours=1))
    assert ahead.status_code == 422 and ahead.json()["detail"]["code"] == "KNOWN_AS_OF_IN_FUTURE"
    back = await _call(client, me, since=now - timedelta(hours=1), until=now - timedelta(hours=2))
    assert back.status_code == 422 and back.json()["detail"]["code"] == "VALIDATION_FAILED"


async def test_changes_names_the_rollback_dry_run_keys(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """For one instant T, the change list since T and a rollback dry run for T name the
    same keys. Fails when the number of keys differs from the plan's four counts, when
    a key of the plan's sample is not listed, or when T at a version's recorded time
    makes one of the two name that version and the other not."""
    now = _now()
    t0, t, tw = (now - timedelta(hours=h) for h in (12, 10, 5))
    _put(ch_client, me, "steady", "never touched", t0)
    _put(ch_client, me, "at-t", "recorded at the instant itself", t)
    _put(ch_client, me, "updated", "old", t0)
    _put(ch_client, me, "updated", "new", tw, created_at=t0)
    _put(ch_client, me, "deleted", "held at t", t0)
    _delete(ch_client, me, "deleted", tw, created_at=t0)
    _put(ch_client, me, "restored", "first life", t0 - timedelta(hours=1))
    _delete(ch_client, me, "restored", t0, created_at=t0 - timedelta(hours=1))
    _put(ch_client, me, "restored", "second life", tw)
    _put(ch_client, me, "created", "after t", tw)
    _put(ch_client, me, "created-and-gone", "after t", tw)
    _delete(ch_client, me, "created-and-gone", tw + timedelta(minutes=1), created_at=tw)
    _put_history_only(ch_client, me, "purged", "held at t, head purged", t0)
    _put_history_only(ch_client, me, "purged", "a later version", tw, created_at=t0)
    body = {"org": me["org"], "namespace": me["namespace"], "as_of": t.isoformat()}
    r = await _post(admin, "namespace.rollback", body)
    assert r.status_code == 200, r.text
    plan = r.json()
    out = await _changes(client, me, since=t)
    listed = set(_kinds(out))
    planned = sum(
        plan[n] for n in ("reinstate", "remove", "skipped_no_head", "skipped_already_gone")
    )
    assert len(listed) == planned, (sorted(listed), plan)
    assert {s["memory_key"] for s in plan["sample"]} <= listed, (plan["sample"], sorted(listed))
    assert listed == {"updated", "deleted", "restored", "created", "created-and-gone", "purged"}
    assert plan["version_at"] >= _stamp(t)
    # One microsecond earlier, both name the version recorded at T.
    earlier = t - timedelta(microseconds=1)
    r = await _post(admin, "namespace.rollback", {**body, "as_of": earlier.isoformat()})
    assert r.status_code == 200, r.text
    before = r.json()
    assert before["remove"] == plan["remove"] + 1, (before, plan)
    assert set(_kinds(await _changes(client, me, since=earlier))) == listed | {"at-t"}


async def test_read_before_rollback_returns_state_before(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """A rollback is recorded at its own time: a read just before it returns the state
    it replaced, and the change list since then names the rollback's keys at the
    rollback's record time."""
    now = _now()
    t0, t, tw = (now - timedelta(hours=h) for h in (12, 10, 5))
    _put(ch_client, me, "fact", "the first value", t0)
    second = _put(ch_client, me, "fact", "the second value", tw, created_at=t0)
    _put(ch_client, me, "newer", "created after t", tw)
    before_rollback = datetime.now(UTC)
    body = {"org": me["org"], "namespace": me["namespace"], "as_of": t.isoformat()}
    r = await _post(admin, "namespace.rollback", {**body, "dry_run": False})
    assert r.status_code == 200, r.text
    assert (r.json()["reinstate"], r.json()["remove"]) == (1, 1), r.text
    get = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "fact"}

    async def _reinstated() -> bool:
        got = (await _post(client, "memory.get", get)).json()
        return bool(got.get("value") == "the first value")

    await eventually(_reinstated, description="the first value as the head")
    then = await _post(client, "memory.get", {**get, "known_as_of": before_rollback.isoformat()})
    assert then.status_code == 200 and then.json()["value"] == "the second value", then.text

    async def _both() -> dict[str, Any] | None:
        out = await _changes(client, me, since=before_rollback)
        return out if len(out["changes"]) == 2 else None

    out = await eventually(_both, description="both keys of the rollback in the change list")
    assert _kinds(out) == {"fact": "revised", "newer": "deleted"}
    for change in out["changes"]:
        assert datetime.fromisoformat(change["recorded_after"]) >= before_rollback
    assert {c["memory_key"]: c["version_before"] for c in out["changes"]}["fact"] == second


async def test_import_and_copy_recorded_at_their_own_time(client, me, ch_client) -> None:
    """A copy and an import are recorded when they are made, whatever the age of what
    they carry: the target's keys are `added` at the time of the call, and a read of
    the target before it finds no record."""
    old = _now() - timedelta(days=3)
    _put(ch_client, me, "source-fact", "an old fact to copy", old)
    target = f"target-{uuid.uuid4().hex[:6]}"
    there = {**me, "namespace": target}
    before = datetime.now(UTC)
    copied = await _post(
        client,
        "memory.copy_to",
        {
            "from_org": me["org"],
            "from_namespace": me["namespace"],
            "memory_key": "source-fact",
            "to_namespace": target,
        },
    )
    assert copied.status_code == 200 and copied.json()["copied"] is True, copied.text
    imported = await _post(
        client,
        "memory.import_curated",
        {
            "org": me["org"],
            "namespace": target,
            "content": "## Deploys\nDeploys go out on Tuesdays.\n\n## Reviews\nTwo reviewers.\n",
            "source_uri": "docs/team.md",
        },
    )
    assert imported.status_code == 200, imported.text
    written = [r["memory_key"] for r in imported.json()["rows"] if r["verdict"] == "written"]
    assert len(written) == 2, imported.text

    async def _all() -> dict[str, Any] | None:
        out = await _changes(client, there, since=old - timedelta(days=1))
        return out if len(out["changes"]) == 3 else None

    out = await eventually(_all, description="the copy and the two imported keys")
    assert _kinds(out) == dict.fromkeys(["source-fact", *written], "added")
    for change in out["changes"]:
        assert datetime.fromisoformat(change["recorded_after"]) >= before
        assert change["version_before"] is None
    earlier = await _changes(client, there, since=old - timedelta(days=1), until=before)
    assert earlier["changes"] == [] and earlier["counts"] == _zero()
    got = await _post(
        client,
        "memory.get",
        {
            "org": me["org"],
            "namespace": target,
            "agent": "*",
            "memory_key": "source-fact",
            "known_as_of": before.isoformat(),
        },
    )
    assert got.status_code == 200 and got.json()["found"] is False, got.text


def _seed_many(ch: Any, me: dict[str, str], t0: datetime, tw: datetime, keys: int = 7) -> None:
    """`keys` keys: the even ones written inside the window, the odd ones edited in it."""
    for n in range(keys):
        if n % 2:
            _put(ch, me, f"k{n}", "old", t0)
            _put(ch, me, f"k{n}", "new", tw, created_at=t0)
        else:
            _put(ch, me, f"k{n}", "first", tw)


async def test_counts_cover_whole_window_when_cut(client, me, ch_client) -> None:
    """With `limit` below the number of changed keys, the counts are the full totals on
    every page, each page before the last names `cut` with the keys still to list, and
    the last page names none. Fails when a page counts only itself, or repeats or
    skips a key."""
    now = _now()
    t0, since, tw, until = (now - timedelta(hours=h) for h in (12, 10, 5, 1))
    _seed_many(ch_client, me, t0, tw)
    pages = await _every_page(client, me, since=since, until=until, limit=3)
    assert [len(p["changes"]) for p in pages] == [3, 3, 1]
    assert [c["memory_key"] for p in pages for c in p["changes"]] == [f"k{n}" for n in range(7)]
    for page in pages:
        assert page["counts"] == _zero(added=4, revised=3)
    cuts = [[g for g in p["coverage"]["gaps"] if g["reason"] == "cut"] for p in pages]
    assert cuts == [
        [{"kind": "memory", "reason": "cut", "count": 4}],
        [{"kind": "memory", "reason": "cut", "count": 1}],
        [],
    ]
    assert [p["coverage"]["complete"] for p in pages] == [False, False, True]


async def test_kinds_filter_keeps_counts(client, me, ch_client) -> None:
    """`kinds` narrows the page and the `cut` count, never the counts."""
    now = _now()
    t0, since, tw, until = (now - timedelta(hours=h) for h in (12, 10, 5, 1))
    _seed_many(ch_client, me, t0, tw)
    pages = await _every_page(client, me, since=since, until=until, kinds=["revised"], limit=2)
    assert [[c["memory_key"] for c in p["changes"]] for p in pages] == [["k1", "k3"], ["k5"]]
    assert all(p["counts"] == _zero(added=4, revised=3) for p in pages)
    assert pages[0]["coverage"]["gaps"] == [{"kind": "memory", "reason": "cut", "count": 1}]
    none = await _changes(client, me, since=since, until=until, kinds=["deleted", "restored"])
    assert none["changes"] == [] and none["counts"] == _zero(added=4, revised=3)
    unknown = await _call(client, me, since=since, until=until, kinds=["renamed"])
    assert unknown.status_code == 422, unknown.text


async def test_cursor_needs_its_bounds_and_filters(client, me, ch_client) -> None:
    """A cursor reads back under the request it was issued for, whatever `limit` says,
    and is the existing 422 under another bound, axis or kind filter."""
    now = _now()
    t0, since, tw, until = (now - timedelta(hours=h) for h in (12, 10, 5, 1))
    _seed_many(ch_client, me, t0, tw)
    asked = {"since": since, "until": until}
    first = await _changes(client, me, **asked, limit=2)
    cursor = first["next_cursor"]
    again = await _changes(client, me, **asked, limit=4, cursor=cursor)
    assert [c["memory_key"] for c in again["changes"]] == ["k2", "k3", "k4", "k5"]
    for other in (
        {"since": since - timedelta(seconds=1)},
        {"until": until - timedelta(seconds=1)},
        {"until": None},
        {"agent": AGENT},
        {"user_id": "-"},
        {"session_id": "-"},
        {"kinds": ["added"]},
    ):
        r = await _call(client, me, **{**asked, **other}, cursor=cursor)
        assert r.status_code == 422, (other, r.text)
        assert "cursor is not one this op issued" in r.json()["detail"]["message"], r.text
    forged = await _call(client, me, **asked, cursor="bm90IGEgY3Vyc29y")
    assert forged.status_code == 422, forged.text


async def test_until_defaults_once_per_read(client, me, ch_client) -> None:
    """A read that sends no `until` uses the first page's now on every page: a key
    written between two pages is in no page and no count, every page answers the same
    `until` and says it was defaulted, and none is marked unsettled."""
    now = _now()
    t0, since, tw = (now - timedelta(hours=h) for h in (12, 10, 5))
    _seed_many(ch_client, me, t0, tw, keys=4)
    first = await _changes(client, me, since=since, limit=2)
    _put(ch_client, me, "k9", "written between two pages", datetime.now(UTC))
    second = await _changes(client, me, since=since, limit=2, cursor=first["next_cursor"])
    assert [c["memory_key"] for c in second["changes"]] == ["k2", "k3"]
    assert second["next_cursor"] is None and second["until"] == first["until"]
    assert second["counts"] == first["counts"] == _zero(added=2, revised=2)
    for page in (first, second):
        cov = page["coverage"]
        assert cov["record_defaulted"] is True and cov["precision"]["settled"] is True
        assert "pending" not in [g["reason"] for g in cov["gaps"]]
    assert second["coverage"]["gaps"] == []
    # A read that starts now holds the new key, and an `until` sent inside the settle
    # window says writes may still arrive.
    fresh = await _changes(client, me, since=since)
    assert "k9" in _kinds(fresh)
    near = await _changes(client, me, since=since, until=datetime.now(UTC))
    assert near["coverage"]["record_defaulted"] is False
    assert {"kind": "memory", "reason": "pending", "count": None} in near["coverage"]["gaps"]


async def test_since_before_the_history_names_the_gap(client, me, ch_client) -> None:
    """A `since` before every version the history holds lists each key as `added` and
    says the time asked is before retained history."""
    now = _now()
    _put(ch_client, me, "k", "the first write", now - timedelta(hours=5))
    out = await _changes(client, me, since=now - timedelta(days=30), until=now - timedelta(hours=1))
    assert _kinds(out) == {"k": "added"}
    assert [g["reason"] for g in out["coverage"]["gaps"]] == ["before_retained_history"]


async def test_history_period_and_cursor(client, me, ch_client) -> None:
    """The period keeps the revisions recorded after `since` and by `until`, and the
    cursor pages them. Fails when a revision outside the period is returned, a page
    repeats or skips one, or the first revision of a period is dropped as a re-emit of
    a predecessor outside it."""
    now = _now()
    times = [now - timedelta(hours=h) for h in (9, 8, 7, 6, 5, 4)]
    versions = [
        _put(ch_client, me, "k", f"text {n}", at, created_at=times[0]) for n, at in enumerate(times)
    ]
    whole = await _history(client, me, "k")
    assert [r["version"] for r in whole["rows"]] == versions[::-1] and whole["next_cursor"] is None
    period = {"since": times[0], "until": times[4]}
    inside = await _history(client, me, "k", **period)
    assert [r["version"] for r in inside["rows"]] == versions[4:0:-1]
    assert inside["next_cursor"] is None
    # The first revision of the period differs from the one before it, outside it.
    assert inside["rows"][-1]["value"] == "text 1"
    seen: list[int] = []
    cursor = None
    for _ in range(5):
        page = await _history(
            client, me, "k", **period, limit=3, **({"cursor": cursor} if cursor else {})
        )
        seen += [r["version"] for r in page["rows"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == versions[4:0:-1]
    # A cursor reads back only under the period and key it was issued for.
    first = await _history(client, me, "k", **period, limit=2)
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "k"}
    for other in ({"until": times[5].isoformat()}, {"memory_key": "other"}, {"since": None}):
        r = await _post(
            client,
            "memory.history",
            {**body, **_wire(period), "cursor": first["next_cursor"], **other},
        )
        assert r.status_code == 422, (other, r.text)


async def test_history_entry_names_actor_and_reason(client, me, ch_client) -> None:
    """Every row names who wrote it and why, and carries the six period fields. Fails
    when a row lacks one, or `held_for.end` is not the next listed revision's recorded
    time."""
    now = _now()
    t1, t2, t3, t4 = (now - timedelta(hours=h) for h in (9, 8, 7, 6))
    stated = now - timedelta(days=40)
    v1 = _put(ch_client, me, "k", "first", t1, source_trace="import:handbook", valid_at=stated)
    _put(ch_client, me, "k", "second", t2, created_at=t1, lock_reason="frozen")
    _put(ch_client, me, "k", "", t3, created_at=t1, redacted_at=t3, redaction_reason="pii")
    _put(
        ch_client,
        me,
        "k",
        "a correction",
        t4,
        created_at=t1,
        source_trace="amend:fix",
        valid_at=stated,
        valid_to=stated + timedelta(days=5),
    )
    # A judged retirement of the first version: stamped one above it.
    _put(ch_client, me, "k", "first", t1, version=v1 + 1, status="superseded", invalid_at=t2)
    rows = (await _history(client, me, "k"))["rows"]
    assert len(rows) == 5
    for row in rows:
        for field in ("actor", "source_class", "written_at", "source_trace", "held_for"):
            assert field in row and row[field] is not None, (field, row)
        assert row["actor"] == "human:first-writer" and row["source_class"] == "asserted"
        assert {"valid_from", "valid_to", "valid_basis", "retired_at", "amend"} <= set(row)
    newest, redacted, locked, retirement, first = rows
    assert (newest["amend"], newest["source_trace"]) == (True, "amend:fix")
    assert datetime.fromisoformat(newest["valid_to"]) == stated + timedelta(days=5)
    assert datetime.fromisoformat(newest["valid_from"]) == stated
    assert newest["held_for"]["end"] is None
    assert redacted["redaction_reason"] == "pii" and redacted["value"] is None
    assert (locked["lock_reason"], locked["amend"]) == ("frozen", False)
    assert locked["valid_basis"] == "first_write"
    assert datetime.fromisoformat(retirement["retired_at"]) == t2
    assert (first["valid_basis"], first["source_trace"]) == ("stated", "import:handbook")
    assert datetime.fromisoformat(first["valid_from"]) == stated and first["retired_at"] is None
    for row, following in zip(rows[1:], rows, strict=False):
        assert row["held_for"]["end"] == following["held_for"]["start"], (row, following)
    for row in rows:
        start = datetime.fromisoformat(row["held_for"]["start"])
        assert start.replace(tzinfo=None) == datetime.fromisoformat(row["written_at"]), row
    # `end` is the next listed revision's, whatever the period and the page hold.
    one = await _history(client, me, "k", since=t1 + timedelta(minutes=1), until=t2, limit=1)
    assert [r["value"] for r in one["rows"]] == ["second"]
    assert one["rows"][0]["held_for"]["end"] == redacted["held_for"]["start"]


async def test_history_period_page_withholds_what_get_by_version_withholds(
    client, me, ch_client
) -> None:
    """A redacted revision and one an expiry anonymized inside a period are markers on
    the first page and on a continuation, as memory.get of that version answers; a
    revision whose text matches a deletion is `withheld: "refused"`."""
    now = _now()
    t1, t2, t3, t4 = (now - timedelta(hours=h) for h in (9, 8, 7, 6))
    _put(ch_client, me, "scrub", "kept text", t1)
    _put(ch_client, me, "scrub", "", t2, created_at=t1, redacted_at=t2, redaction_reason="pii")
    _put(ch_client, me, "scrub", "head text", t3, created_at=t1)
    _put(ch_client, me, "anon", "private then", t1)
    _put(ch_client, me, "anon", "private later", t2, created_at=t1)
    _put(
        ch_client,
        me,
        "anon",
        "",
        t3,
        created_at=t1,
        redacted_at=t3,
        redaction_reason="expired:anonymize",
    )
    period = {"since": t1 - timedelta(minutes=1), "until": t4}
    get = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    for key in ("scrub", "anon"):
        rows: list[dict[str, Any]] = []
        cursor = None
        for _ in range(4):
            page = await _history(
                client, me, key, **period, limit=1, **({"cursor": cursor} if cursor else {})
            )
            rows += page["rows"]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert len(rows) == 3, rows
        for row in rows:
            exact = await _post(
                client, "memory.get", {**get, "memory_key": key, "version": row["version"]}
            )
            assert row["value"] == exact.json().get("value"), (key, row, exact.text)
        if key == "anon":
            assert all(r["value"] is None for r in rows)
            assert all(r["redaction_reason"] == "expired:anonymize" for r in rows)
            # Each page holds one revision: the two below the anonymized one are on
            # continuation pages, and carry the time it was anonymized all the same.
            assert [r["redacted_at"] for r in rows] == [rows[0]["redacted_at"]] * 3, rows
            at = datetime.fromisoformat(rows[0]["redacted_at"])
            assert at.replace(tzinfo=None) == t3.replace(tzinfo=None)
    # A text its writer deleted, held by an older revision of another key: the revision
    # is listed with no text, on the first page of a period and on a continuation.
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    started = datetime.now(UTC) - timedelta(seconds=5)
    for key, value in (("copy", secret), ("copy", "replaced"), ("original", secret)):
        r = await _post(client, "memory.set", {**get, "memory_key": key, "value": value})
        assert r.status_code == 200, r.text
    r = await _post(client, "memory.delete", {**get, "memory_key": "original"})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text
    for limit in (2, 1):
        rows, cursor = [], None
        for _ in range(3):
            page = await _history(
                client,
                me,
                "copy",
                since=started,
                limit=limit,
                **({"cursor": cursor} if cursor else {}),
            )
            rows += page["rows"]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert [(r["value"], r["withheld"]) for r in rows] == [
            ("replaced", None),
            (None, "refused"),
        ], rows
        assert secret not in str(rows)


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
async def test_changes_during_running_erasure_excludes_scope_from_counts(
    client, me, ch_client, scope_type: str
) -> None:
    """While an erasure that may reach the rows is unfinished, neither a page nor a
    count holds them: a namespace erasure answers as an empty namespace, a user erasure
    drops the user's keys and every key that holds a version a consolidation wrote.
    Fails when a count still includes a dropped key, or the answer names the erasure."""
    now = _now()
    t0, since, tw, until = (now - timedelta(hours=h) for h in (12, 10, 5, 1))
    _put(ch_client, me, "theirs", "being erased", tw, user_id="alice")
    _put(ch_client, me, "merged", "from several users", t0, tags=["consolidated"])
    _put(ch_client, me, "merged", "edited since", tw, created_at=t0)
    _put(ch_client, me, "other", "someone else's", tw)
    # A key no erasure drops, older than `since`: the history starts before the window
    # with or without the keys a user erasure drops.
    _put(ch_client, me, "steady", "held before the window", t0)
    asked = {"since": since, "until": until}
    before = await _changes(client, me, **asked)
    assert _kinds(before) == {"merged": "revised", "other": "added", "theirs": "added"}
    first = await _changes(client, me, **asked, limit=1)
    value = "alice" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        during = await _changes(client, me, **asked)
        if scope_type == "user_id":
            assert _kinds(during) == {"other": "added"}
            assert during["counts"] == _zero(added=1)
        else:
            assert during["changes"] == [] and during["counts"] == _zero()
        assert during["coverage"]["gaps"] == [] and "eras" not in str(during)
        # A continuation of a read that started before the erasure counts again.
        later = await _changes(client, me, **asked, limit=1, cursor=first["next_cursor"])
        assert later["counts"] == during["counts"]
        assert set(_kinds(later)) <= {"other"}
        own = await _changes(client, me, **asked, user_id="alice")
        assert own["changes"] == [] and own["counts"] == _zero()
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)


async def test_changes_during_running_user_erasure_starts_no_history_of_what_it_drops(
    client, me, ch_client
) -> None:
    """A namespace whose only keys are those an unfinished user erasure drops, the
    user's own and one that holds a version a consolidation wrote, all written after
    `since`. The answer is that of an empty namespace: no change, zero counts and a
    complete coverage. Fails when the history start still counts a dropped key, which
    names `before_retained_history` beside a list that holds nothing."""
    now = _now()
    since, tw, until = (now - timedelta(hours=h) for h in (10, 5, 1))
    _put(ch_client, me, "theirs", "being erased", tw, user_id="alice")
    _put(ch_client, me, "merged", "from several users", tw, tags=["consolidated"])
    asked = {"since": since, "until": until}
    before = await _changes(client, me, **asked)
    assert _kinds(before) == {"merged": "added", "theirs": "added"}
    assert [g["reason"] for g in before["coverage"]["gaps"]] == ["before_retained_history"]
    erasure_id = _ledger_row(ch_client, me, "user_id", "alice", "in_progress")
    try:
        during = await _changes(client, me, **asked)
        assert during["changes"] == [] and during["counts"] == _zero()
        assert during["coverage"]["complete"] is True and during["coverage"]["gaps"] == []
        assert "eras" not in str(during)
    finally:
        _ledger_version(ch_client, me, erasure_id, "user_id", "alice", "completed", 2)


async def test_changes_after_user_erasure_lists_nothing_of_the_user(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """After a user erasure, a window that ends before it holds nothing of the user,
    and the answer is the one a namespace that never held the user's key gives: a key
    that is gone never confirms it existed."""
    now = _now()
    since, tw, until = (now - timedelta(hours=h) for h in (10, 5, 1))
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _put(ch_client, me, "theirs", "alice's note", tw, user_id=user)
    _put(ch_client, me, "other", "bob's note", tw, user_id="bob")
    _put(ch_client, me, "steady", "held before the window", since - timedelta(hours=1))
    asked = {"since": since, "until": until}
    assert set(_kinds(await _changes(client, me, **asked))) == {"theirs", "other"}
    r = await _post(
        admin,
        "erasure.request",
        {"org": me["org"], "scope_type": "user_id", "scope_value": user, "requester": "o@l.test"},
    )
    assert r.status_code == 200, r.text
    out = await _changes(client, me, **asked)
    assert _kinds(out) == {"other": "added"} and out["counts"] == _zero(added=1)
    assert out["coverage"]["gaps"] == [] and user not in str(out)
    own = await _changes(client, me, **asked, user_id=user)
    assert own["changes"] == [] and own["counts"] == _zero()
    never = await _changes(client, me, **asked, user_id=f"never-{uuid.uuid4().hex[:6]}")
    assert own == never


@pytest.mark.parametrize("listed", [False, True])
async def test_changes_after_namespace_erasure_is_empty(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
    listed: bool,
) -> None:
    """After a namespace erasure, a window that ends before it has no entry and zero
    counts, as a single namespace or a list, and names no gap an empty
    namespace would not name."""
    now = _now()
    since, tw, until = (now - timedelta(hours=h) for h in (10, 5, 1))
    _put(ch_client, me, "k", "erased with the namespace", tw)
    asked = {"since": since, "until": until}
    assert _kinds(await _changes(client, me, **asked)) == {"k": "added"}
    r = await _post(
        admin,
        "erasure.request",
        {
            "org": me["org"],
            "scope_type": "namespace_list" if listed else "namespace",
            "scope_value": (
                f'{{"namespaces": ["{me["namespace"]}"]}}' if listed else me["namespace"]
            ),
            "requester": "ops@loom.test",
            **({"external": False} if listed else {}),
        },
    )
    assert r.status_code == 200, r.text
    for fields in (asked, {"since": since}, {**asked, "user_id": "-"}):
        out = await _changes(client, me, **fields)
        assert out["changes"] == [] and out["counts"] == _zero(), out
        assert out["next_cursor"] is None and "erased with the namespace" not in str(out)
        assert not {g["reason"] for g in out["coverage"]["gaps"]} & {"pending", "cut"}


async def test_changes_retention_window_hides_keys_and_names_window(client, me, ch_client) -> None:
    """Under a retention window, a key whose current life is past the window is in no
    page and no count, a key its writer keeps with a later expiry included, and the
    coverage names the window."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    old = now - timedelta(days=60)
    tw = now - timedelta(hours=5)
    _put(ch_client, me, "old", "past its window", old)
    _put(ch_client, me, "old", "edited in the window asked", tw, created_at=old)
    _put(ch_client, me, "kept", "kept by its expiry", old, expires_at=now + timedelta(days=30))
    _put(
        ch_client,
        me,
        "kept",
        "edited",
        tw,
        created_at=old,
        expires_at=now + timedelta(days=30),
    )
    _put(ch_client, me, "expired", "its own expiry has passed", tw, expires_at=now - timedelta(1))
    _put(ch_client, me, "young", "inside the window", tw)
    out = await _changes(
        client, me, since=now - timedelta(hours=10), until=now - timedelta(hours=1)
    )
    assert _kinds(out) == {"young": "added"} and out["counts"] == _zero(added=1)
    cov = out["coverage"]
    assert cov["retention_days"] == 30
    assert cov["gaps"] == [{"kind": "memory", "reason": "retention_window", "count": None}]
    assert "past its window" not in str(out)


async def test_changes_retention_window_judges_the_head_a_read_by_key_judges(
    client, me, ch_client
) -> None:
    """Under a retention window, a key changed inside a past window, then deleted and
    written again after `until`, is listed exactly when a read by key at `until` serves
    it. Fails when the deadline is read from the life that held the change: a key whose
    head has passed its own expiry is listed, and a key whose head is kept is not. Fails
    too when the head alone decides: a change in an earlier life that the window has
    removed is listed."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    since, tw, until = (now - timedelta(hours=h) for h in (10, 5, 1))
    gone, born = now - timedelta(minutes=30), now - timedelta(minutes=20)
    lapsed, old = now - timedelta(minutes=1), now - timedelta(days=60)
    _put(ch_client, me, "head-lapsed", "changed in the window", tw)
    _delete(ch_client, me, "head-lapsed", gone, created_at=tw)
    _put(ch_client, me, "head-lapsed", "written again", born, expires_at=lapsed)
    _put(ch_client, me, "head-kept", "changed in the window", tw, expires_at=lapsed)
    _delete(ch_client, me, "head-kept", gone, created_at=tw, expires_at=lapsed)
    _put(ch_client, me, "head-kept", "written again", born)
    _put(ch_client, me, "life-left", "first life", old)
    _put(ch_client, me, "life-left", "changed in the window", tw, created_at=old)
    _delete(ch_client, me, "life-left", gone, created_at=old)
    _put(ch_client, me, "life-left", "second life", born)
    served = {
        key: (await _get(client, me, key, known_as_of=until))["verdict"]
        for key in ("head-lapsed", "head-kept", "life-left")
    }
    assert served == {
        "head-lapsed": "not_retained",
        "head-kept": "value",
        "life-left": "not_retained",
    }
    out = await _changes(client, me, since=since, until=until)
    assert _kinds(out) == {"head-kept": "added"} and out["counts"] == _zero(added=1), out


async def test_changes_scope_of_a_narrowed_token(
    client, me, ch_client, control_plane_url, mint_test_token
) -> None:
    """A token bounded to one user reads and counts only that user's keys, and its
    answer is the one a namespace that holds only those keys gives."""
    now = _now()
    since, tw, until = (now - timedelta(hours=h) for h in (10, 5, 1))
    _put(ch_client, me, "mine", "u1's note", tw, user_id="u1")
    _put(ch_client, me, "theirs", "u2's note", tw, user_id="u2")
    _put(ch_client, me, "shared", "the team's note", tw)
    asked = {"since": since, "until": until}
    wide = await _changes(client, me, **asked)
    assert wide["counts"] == _zero(added=3)
    token = mint_test_token(
        org=me["org"], namespaces=[me["namespace"]], roles=["viewer"], read_user_id="u1"
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as narrowed:
        out = await _changes(narrowed, me, **asked)
        assert "theirs" not in _kinds(out) and "u2" not in str(out)
        assert out["counts"]["added"] == len(out["changes"]) < 3
        own = await _changes(narrowed, me, **asked, user_id="u1")
        assert _kinds(own) == {"mine": "added"} and own["counts"] == _zero(added=1)
        # Another user's axis is refused at the gate, as on every scoped read.
        other = await _call(narrowed, me, **asked, user_id="u2")
        assert other.status_code == 403, other.text


async def test_changes_writes_one_exposure_row_and_nothing_else(client, me, ch_client) -> None:
    """The read touches no row: no insert into the memory, vector or usage tables under
    the request's tag and no receipt, and the exposure ledger holds one row naming the
    page's keys."""
    now = _now()
    since, tw, until = (now - timedelta(hours=h) for h in (10, 5, 1))
    _put(ch_client, me, "k1", "read only", tw)
    _put(ch_client, me, "k2", "read only too", tw)
    r = await _call(client, me, since=since, until=until)
    assert r.status_code == 200 and set(_kinds(r.json())) == {"k1", "k2"}, r.text
    request_id = r.headers["X-Request-Id"]

    async def _exposed() -> list[Any] | None:
        rows = ch_client.query(
            "SELECT returned_keys, request_id FROM loom.memory_exposures"
            " WHERE org = {org:String} AND operation = 'memory.changes'",
            parameters={"org": me["org"]},
        ).result_rows
        return list(rows) or None

    exposed = await eventually(_exposed, description="the exposure-ledger row of the read")
    assert [(sorted(keys), rid) for keys, rid in exposed] == [(["k1", "k2"], request_id)]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    logged = ch_client.query(
        "SELECT query_kind, query FROM system.query_log WHERE type = 'QueryFinish'"
        " AND position(log_comment, {rid:String}) > 0",
        parameters={"rid": request_id},
    ).result_rows
    assert logged, "the request's statements are tagged with its id"
    written = (
        "loom.memory ",
        "loom.memory_versions",
        "loom.memory_embeddings",
        "loom.memory_usage",
        "loom.read_receipts",
    )
    assert [q for kind, q in logged if kind == "Insert" and any(t in q for t in written)] == []
    counts = ch_client.query(
        "SELECT count(), max(recall_count) FROM loom.memory WHERE org = {org:String}",
        parameters={"org": me["org"]},
    ).result_rows[0]
    assert tuple(counts) == (2, 0)
    for table in ("loom.memory_usage_events", "loom.read_receipts"):
        held = ch_client.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}}",
            parameters={"org": me["org"]},
        ).result_rows[0][0]
        assert held == 0, table


_STRESS_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, updated_at, actor, source_class, tombstoned_at, status"
)
# Key `k` holds ten versions. Those of the first `changed` keys are a day apart, and the
# last is a delete for one key in five; those of the other keys are an hour apart, all
# inside the first day.
_STRESS_ROWS = """
    SELECT {org:String}, {ns:String},
           concat('agent-', toString(k % 5)),
           concat('u', leftPad(toString(k % 100), 3, '0')), '-',
           concat('key/', leftPad(toString(k), 7, '0')),
           toUUID(concat('00000000-0000-4000-8000-', leftPad(lower(hex(k)), 12, '0'))),
           'semantic', concat('text ', toString(k), ' at version ', toString(v)) AS text,
           lower(hex(SHA256(text))),
           {base:UInt64} + v * if(k < {changed:UInt64}, 86400000000000, 3600000000000) + k * 1000,
           toDateTime({created:UInt32}, 'UTC'), toDateTime({created:UInt32}, 'UTC'),
           'human:first-writer', 'asserted',
           if(v = 9 AND k % 5 = 0 AND k < {changed:UInt64}, toDateTime({created:UInt32}, 'UTC'),
              NULL),
           if(v = 9 AND k % 5 = 0 AND k < {changed:UInt64}, 'tombstoned', 'active')
    FROM (SELECT number % {keys:UInt64} AS k, intDiv(number, {keys:UInt64}) AS v
          FROM numbers({rows:UInt64}))
"""


@pytest.mark.slow
async def test_window_of_many_keys_pages_to_the_end(client, me, ch_client) -> None:
    """A window in which two keys in five of a namespace changed, paged to the end.
    Fails when the counts differ from the sum of the pages, a key repeats or is missed,
    or a page of 500 is over its budget at p95."""
    base = _now() - timedelta(days=12)
    ch_client.command(
        f"INSERT INTO loom.memory_versions ({_STRESS_COLUMNS}) {_STRESS_ROWS}",
        parameters={
            "org": me["org"],
            "ns": me["namespace"],
            "keys": NAMESPACE_KEYS,
            "changed": STRESS_KEYS,
            "rows": NAMESPACE_KEYS * 10,
            "base": _stamp(base),
            "created": int(base.timestamp()),
        },
    )
    asked = {"since": base + timedelta(days=4, hours=12), "until": base + timedelta(days=10)}
    seen: list[str] = []
    counts: dict[str, int] | None = None
    took: list[float] = []
    cursor = None
    while True:
        started = time.perf_counter()
        page = await _changes(
            client, me, **asked, limit=500, **({"cursor": cursor} if cursor else {})
        )
        took.append(time.perf_counter() - started)
        seen += [c["memory_key"] for c in page["changes"]]
        counts = counts or page["counts"]
        assert page["counts"] == counts
        cursor = page["next_cursor"]
        if cursor is None:
            break
    deleted = len(range(0, STRESS_KEYS, 5))
    assert counts == _zero(deleted=deleted, revised=STRESS_KEYS - deleted)
    assert len(seen) == len(set(seen)) == STRESS_KEYS == sum(counts.values())
    # One kind in five of the changed keys: a page reads on past the keys that are not
    # of the kind, in more than one statement, and still lists each key once.
    of_kind = [
        c["memory_key"]
        for page in await _every_page(client, me, **asked, kinds=["deleted"], limit=150)
        for c in page["changes"]
    ]
    assert len(of_kind) == len(set(of_kind)) == deleted
    assert set(of_kind) <= set(seen)
    p95 = sorted(took)[math.ceil(len(took) * 0.95) - 1]
    print(
        f"\nmemory.changes: {STRESS_KEYS:,} changed keys of {NAMESPACE_KEYS:,},"
        f" {NAMESPACE_KEYS * 10:,} versions, {len(took)} pages"
        f" of 500: first {took[0] * 1000:.0f} ms, median {statistics.median(took) * 1000:.0f} ms,"
        f" p95 {p95 * 1000:.0f} ms"
    )
    assert p95 <= PAGE_BUDGET_S, f"a page of 500 took {p95:.2f} s at p95"
