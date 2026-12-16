"""memory.list at a past record time or about a world time, against the server and a
ClickHouse the run started.

Each test writes versions with stamps of its own choosing straight into `loom.memory`
(the history view copies them into the version mirror), then lists through the wire.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity
from tests.integration.test_past_time_get import (
    AGENT,
    PAST_FIELDS,
    _drop_history,
    _ledger_row,
    _ledger_version,
    _now,
    _post,
    _put,
    _put_history_only,
    _register,
    _stamp_head_deleted,
    _wire,
    admin,  # noqa: F401 — the fixture of an org admin's client, used by name
)

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-list")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _body(me: dict[str, str], **fields: Any) -> dict[str, Any]:
    return {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, **_wire(fields)}


async def _call(client: httpx.AsyncClient, me: dict[str, str], **fields: Any) -> httpx.Response:
    return await client.post("/v1/memory.list", json=_body(me, **fields))


async def _list(client: httpx.AsyncClient, me: dict[str, str], **fields: Any) -> dict[str, Any]:
    r = await _call(client, me, **fields)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _keys(out: dict[str, Any]) -> list[str]:
    return [e["memory_key"] for e in out["entries"]]


async def _export(
    client: httpx.AsyncClient, me: dict[str, str], between: Any = None, **fields: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Every page of one list, following `next_cursor`; `between` runs after each page.
    Returns the entries and each page's coverage."""
    entries: list[dict[str, Any]] = []
    coverages: list[dict[str, Any]] = []
    cursor = None
    for _ in range(200):
        out = await _list(client, me, **fields, **({"cursor": cursor} if cursor else {}))
        entries += out["entries"]
        coverages.append(out["coverage"])
        assert (out["next_cursor"] is not None) == out["truncated"]
        cursor = out["next_cursor"]
        if cursor is None:
            return entries, coverages
        if between is not None:
            between()
    raise AssertionError("the cursor never ended")


# ---------------------------------------------------------------- the record time


async def test_list_at_k_excludes_later_keys_and_edits(client, me, ch_client) -> None:
    """A key written after K is not listed, and a key edited after K shows the text,
    actor and source class it had then."""
    now = _now()
    t1, t2 = now - timedelta(hours=5), now - timedelta(hours=2)
    v1 = _put(ch_client, me, "edited", "text of then", t1)
    _put(
        ch_client,
        me,
        "edited",
        "text of now",
        t2,
        created_at=t1,
        actor="agent:second-writer",
        source_class="derived",
    )
    _put(ch_client, me, "later", "written after", t2)
    out = await _list(client, me, known_as_of=now - timedelta(hours=3))
    assert _keys(out) == ["edited"]
    entry = out["entries"][0]
    assert (entry["value"], entry["version"], entry["verdict"]) == ("text of then", v1, "value")
    assert (entry["actor"], entry["source_class"]) == ("human:first-writer", "asserted")
    assert (entry["since"], entry["superseded_at"] is not None) == ("changed", True)
    assert (out["total"], out["today"], out["namespace_version"]) == (0, 0, "")
    cov = out["coverage"]
    assert (cov["clock"], cov["record_defaulted"], cov["complete"]) == ("record", False, True)
    assert [(k["kind"], k["level"]) for k in cov["kinds"]] == [
        ("memory", "exact"),
        ("shared", "none"),
    ]
    assert cov["todays"] == ["access"]
    assert "later" in _keys(await _list(client, me))


async def test_list_at_k_matches_the_present_list_of_then(client, me, ch_client) -> None:
    """The list at the instant of an earlier present-time list names the same keys and
    versions, whatever was written since."""
    now = _now()
    base = now - timedelta(hours=6)
    for i in range(6):
        _put(ch_client, me, f"k{i}", f"text {i}", base + timedelta(minutes=i))
    _put(ch_client, me, "gone", "deleted before", base)
    _put(ch_client, me, "gone", "deleted before", base + timedelta(minutes=30), tombstoned_at=base)
    _put(ch_client, me, "trial", "on trial", base, status="proposed")
    then = {e["memory_key"]: e["version"] for e in (await _list(client, me))["entries"]}
    assert set(then) == {f"k{i}" for i in range(6)}
    later = now - timedelta(hours=1)
    _put(ch_client, me, "k0", "edited", later, created_at=base)
    _put(ch_client, me, "k1", "text 1", later, created_at=base, tombstoned_at=later)
    _put(ch_client, me, "new", "new key", later)
    out = await _list(client, me, known_as_of=now - timedelta(hours=2))
    assert {e["memory_key"]: e["version"] for e in out["entries"]} == then
    assert _keys(out) == sorted(then)
    with_trial = await _list(
        client, me, known_as_of=now - timedelta(hours=2), include_proposed=True
    )
    assert set(_keys(with_trial)) == set(then) | {"trial"}


async def test_expired_row_is_listed_until_its_sweep_version(client, me, ch_client) -> None:
    """A row past `expires_at` at K is listed, as today's list lists one until the sweep;
    the version the sweep wrote removes it."""
    now = _now()
    t1, swept = now - timedelta(hours=6), now - timedelta(hours=2)
    _put(ch_client, me, "ttl", "short lived", t1, expires_at=now - timedelta(hours=5))
    _put(ch_client, me, "ttl", "short lived", swept, created_at=t1, tombstoned_at=swept)
    before = await _list(client, me, known_as_of=now - timedelta(hours=3))
    assert _keys(before) == ["ttl"] and before["entries"][0]["since"] == "deleted"
    assert _keys(await _list(client, me, known_as_of=now - timedelta(hours=1))) == []


async def test_export_is_one_instant(client, me, ch_client) -> None:
    """Writes land between the pages of one list: every page reads the first page's
    record time, no key repeats or is skipped, and none of the writes shows."""
    now = _now()
    base = now - timedelta(hours=6)
    for i in range(9):
        _put(ch_client, me, f"k{i:02d}", f"text {i}", base + timedelta(seconds=i))
    held = {f"k{i:02d}": f"text {i}" for i in range(9)}
    writes = iter(range(100))

    def between() -> None:
        n = next(writes)
        # stamped after any record time a page of this test reads at
        at = datetime.now(UTC) + timedelta(seconds=2, milliseconds=n)
        _put(ch_client, me, f"a-new-{n}", "before the cursor", at)
        _put(ch_client, me, f"z-new-{n}", "after the cursor", at)
        _put(ch_client, me, "k08", f"edited {n}", at, created_at=base)

    # With `as_of` alone the record time is the first page's now: no page names it.
    for fields in ({"as_of": now}, {"known_as_of": now - timedelta(hours=1)}):
        entries, coverages = await _export(client, me, between, limit=2, **fields)
        assert {e["memory_key"]: e["value"] for e in entries} == held, fields
        assert [e["memory_key"] for e in entries] == sorted(held), fields
        assert len(coverages) == 5
        assert len({c["known_as_of"] for c in coverages}) == 1, coverages
        assert {c["record_defaulted"] for c in coverages} == {"as_of" in fields}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("offset", 3),
        ("sort_by", "score"),
        ("quotas", {"semantic": 2}),
        ("count_only", True),
        ("known_version", "17"),
        ("include_tombstoned", True),
        ("contains", "text"),
    ],
)
async def test_unsupported_options_refused_with_time_field(
    client, me, field: str, value: Any
) -> None:
    """An argument only today's state answers is refused beside a time field, by name."""
    r = await _call(client, me, known_as_of=_now() - timedelta(hours=1), **{field: value})
    assert r.status_code == 422, r.text
    error = r.json()["detail"]
    assert error["code"] == "PAST_TIME_UNSUPPORTED" and field in error["message"], error


async def test_cursor_needs_its_time_fields_and_filters(client, me, ch_client) -> None:
    """A cursor is refused with no time field, another instant, another filter and in
    another namespace; with its own request it continues."""
    now = _now()
    for i in range(3):
        _put(ch_client, me, f"k{i}", "text", now - timedelta(hours=4))
    k = now - timedelta(hours=1)
    first = await _list(client, me, known_as_of=k, limit=1)
    cursor = first["next_cursor"]
    assert cursor and _keys(first) == ["k0"]
    assert _keys(await _list(client, me, known_as_of=k, limit=2, cursor=cursor)) == ["k1", "k2"]
    for other in (
        {},
        {"known_as_of": k - timedelta(minutes=1)},
        {"known_as_of": k, "as_of": k},
        {"known_as_of": k, "prefix": "k"},
        {"known_as_of": k, "namespace": "another"},
        {"known_as_of": k, "user_id": "someone"},
    ):
        r = await _call(client, me, **{"cursor": cursor, **other})
        assert r.status_code == 422 and "cursor is not one this op issued" in r.text, r.text
    r = await _call(client, me, known_as_of=k, cursor="bm90IGEgY3Vyc29y")
    assert r.status_code == 422, r.text


async def test_stated_dates_only_alone_refused(client, me) -> None:
    r = await _call(client, me, stated_dates_only=True)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text


# ---------------------------------------------------------------- the world time


async def test_a_page_about_a_world_time_holds_its_limit(client, me, ch_client) -> None:
    """With a world time a key that does not apply then takes no place on a page: a
    page holds `limit` applying keys while more follow, and the cursor is present only
    when one does."""
    now = _now()
    base = now - timedelta(hours=6)
    world = now - timedelta(days=30)
    applying = []
    for i in range(8):
        starts = world - timedelta(days=1) if i % 3 == 0 else world + timedelta(days=1)
        _put(ch_client, me, f"k{i}", f"text {i}", base, valid_at=starts)
        if i % 3 == 0:
            applying.append(f"k{i}")
    assert applying == ["k0", "k3", "k6"]
    first = await _list(client, me, limit=2, as_of=world)
    assert _keys(first) == ["k0", "k3"] and first["truncated"] and first["next_cursor"]
    assert first["coverage"]["valid_basis"] == {"stated": 2, "anchor": 0, "first_write": 0}
    last = await _list(client, me, limit=2, as_of=world, cursor=first["next_cursor"])
    assert _keys(last) == ["k6"] and not last["truncated"] and last["next_cursor"] is None
    # The keys after the last applying one are read by the page that ends the list.
    whole = await _list(client, me, limit=3, as_of=world)
    assert _keys(whole) == applying and whole["next_cursor"] is None
    assert all(e["valid_basis"] == "stated" for e in whole["entries"])
    assert all(c["clock"] == "world" for c in (first["coverage"], last["coverage"]))


async def test_stated_dates_only_drops_fallbacks(client, me, ch_client) -> None:
    """`stated_dates_only` leaves out an entry dated by a fallback and counts it."""
    now = _now()
    base = now - timedelta(hours=6)
    _put(ch_client, me, "stated", "dated by its writer", base, valid_at=base)
    _put(ch_client, me, "undated", "dated by its first write", base)
    both = await _list(client, me, as_of=now)
    assert _keys(both) == ["stated", "undated"]
    assert {"kind": "memory", "reason": "date_not_stated", "count": 1} in both["coverage"]["gaps"]
    only = await _list(client, me, as_of=now, stated_dates_only=True)
    assert _keys(only) == ["stated"]
    assert {"kind": "memory", "reason": "date_not_stated", "count": 1} in only["coverage"]["gaps"]
    assert only["coverage"]["valid_basis"]["stated"] == 1
    # About the record alone the rule leaves the undated key out too, and the page
    # counts it as a read of that key does.
    held = await _list(client, me, known_as_of=now - timedelta(hours=1), stated_dates_only=True)
    assert _keys(held) == ["stated"]
    assert {"kind": "memory", "reason": "date_not_stated", "count": 1} in held["coverage"]["gaps"]
    assert held["coverage"]["complete"] is False


async def test_deleted_since_marked(client, me, ch_client) -> None:
    """A key deleted since is listed with the text it had and says so; it is not
    restored."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    _put(ch_client, me, "k", "kept in history", t1)
    _put(ch_client, me, "k", "kept in history", t2, created_at=t1, tombstoned_at=t2)
    out = await _list(client, me, known_as_of=t1 + timedelta(minutes=30))
    assert [(e["memory_key"], e["value"], e["since"]) for e in out["entries"]] == [
        ("k", "kept in history", "deleted")
    ]
    assert _keys(await _list(client, me)) == []
    assert _keys(await _list(client, me, known_as_of=t2 + timedelta(minutes=30))) == []


async def test_list_since_ignores_touch_and_reemit(client, me, ch_client) -> None:
    """A newer version with the same content and status (a touch, an entity re-emit) is
    not a change: the entry says `current`, where an edit says `changed`."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    _put(ch_client, me, "edited", "old text", t1)
    _put(ch_client, me, "edited", "new text", t2, created_at=t1)
    _put(ch_client, me, "touched", "same text", t1)
    _put(ch_client, me, "touched", "same text", t2, created_at=t1, recall_count=3)
    _put(ch_client, me, "tagged", "same text", t1)
    _put(ch_client, me, "tagged", "same text", t2, created_at=t1, entities=["Vault"])
    out = await _list(client, me, known_as_of=now - timedelta(hours=3))
    assert [(e["memory_key"], e["since"]) for e in out["entries"]] == [
        ("edited", "changed"),
        ("tagged", "current"),
        ("touched", "current"),
    ]
    # A version above the one served is named whether or not it changed the content.
    assert all(e["superseded_at"] is not None for e in out["entries"])


async def test_content_filters_judge_the_version_of_then(client, me, ch_client) -> None:
    """A tag, a type and a pin removed since still match at K, and one added since
    does not."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    k = now - timedelta(hours=3)
    _put(ch_client, me, "was", "text", t1, tags=["Alpha"], pinned=1, source_trace="run:1")
    _put(ch_client, me, "was", "text", t2, created_at=t1, tags=[], memory_type="episodic")
    _put(ch_client, me, "now", "text", t1)
    _put(ch_client, me, "now", "text", t2, created_at=t1, tags=["alpha"], pinned=1)
    for filters in (
        {"tags": ["alpha"]},
        {"tags": ["alpha", "beta"]},
        {"pinned_only": True},
        {"source_trace": "run:1"},
    ):
        assert _keys(await _list(client, me, known_as_of=k, **filters)) == ["was"], filters
        assert _keys(await _list(client, me, known_as_of=k, as_of=now, **filters)) == ["was"]
    assert (
        _keys(await _list(client, me, known_as_of=k, tags=["alpha", "beta"], tags_every=True)) == []
    )
    assert _keys(await _list(client, me, known_as_of=k, memory_type="episodic")) == []
    assert _keys(await _list(client, me, known_as_of=k, prefix="no")) == ["now"]


# ---------------------------------------------------------------- content that is gone


async def test_list_redacted_and_anonymized_are_markers(client, me, ch_client) -> None:
    """A redacted version and every version at or below an anonymizing expiry are listed
    as markers with no text; a version above the expiry is served."""
    now = _now()
    t1, t2, t3 = (now - timedelta(hours=h) for h in (6, 4, 2))
    _put(ch_client, me, "anon", "a private note", t1)
    _put(
        ch_client,
        me,
        "anon",
        "",
        t2,
        created_at=t1,
        redacted_at=t2,
        redaction_reason="expired:anonymize",
    )
    _put(ch_client, me, "anon", "written again", t3, created_at=t1)
    _put(ch_client, me, "red", "", t1, redacted_at=t1, redaction_reason="pii")
    out = await _list(client, me, known_as_of=t1 + timedelta(minutes=30))
    by_key = {e["memory_key"]: e for e in out["entries"]}
    assert set(by_key) == {"anon", "red"} and "a private note" not in str(out)
    for entry in by_key.values():
        assert (entry["verdict"], entry["value"], entry["content_sha256"]) == ("redacted", None, "")
        assert entry["redacted_at"] is not None or entry["memory_key"] == "anon"
    assert by_key["red"]["redaction_reason"] == "pii"
    above = await _list(client, me, known_as_of=t3 + timedelta(minutes=30), prefix="anon")
    assert [(e["verdict"], e["value"]) for e in above["entries"]] == [("value", "written again")]


async def test_list_high_key_carries_no_value(client, me, ch_client) -> None:
    """A key that is `high` in any version is listed as today's list lists a `high`
    row: labelled, with no value, hash or entities, also for a version written before
    the label."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    _put(ch_client, me, "k", "labelled later", t1, entities=["Vault"])
    _put(ch_client, me, "k", "labelled later", t2, created_at=t1, sensitivity="high")
    out = await _list(client, me, known_as_of=t1 + timedelta(minutes=30))
    entry = out["entries"][0]
    assert (entry["sensitivity"], entry["value"], entry["content_sha256"]) == ("high", None, "")
    assert entry["entities"] == [] and "labelled later" not in str(out)
    # The label is on the entry whatever `fields` names, so a reader that asks for the
    # value and not the label is still told why the value is absent. These are the
    # fields the dashboard's list at another time asks for. `said_by` and `stage` ride
    # every entry too: both are "" for a row with no speaker tag that is neither a coding
    # capture nor a decision.
    page_fields = ["memory_key", "memory_type", "value", "agent", "user_id", "session_id"]
    cut = await _list(
        client, me, known_as_of=t1 + timedelta(minutes=30), fields=[*page_fields, "recorded_at"]
    )
    shown = cut["entries"][0]
    assert shown.pop("recorded_at")
    assert shown == {
        "memory_key": "k",
        "memory_type": "semantic",
        "value": None,
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "sensitivity": "high",
        "said_by": "",
        "stage": "",
        "verdict": "value",
        "withheld": None,
        "since": "current",
    }


async def test_list_refused_value_withheld(client, me) -> None:
    """A text its writer deleted is not returned by a list of the past of another key
    that held it."""
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    for key, value in (("copy", secret), ("copy", "replaced"), ("original", secret)):
        r = await client.post("/v1/memory.set", json={**body, "memory_key": key, "value": value})
        assert r.status_code == 200, r.text
    first = (await client.post("/v1/memory.history", json={**body, "memory_key": "copy"})).json()
    copy_version = min(row["version"] for row in first["rows"])
    held_at = datetime.fromtimestamp(0, tz=UTC) + timedelta(microseconds=copy_version // 1000 + 1)
    served = await _list(client, me, known_as_of=held_at, prefix="copy")
    assert [e["value"] for e in served["entries"]] == [secret]
    r = await client.post("/v1/memory.delete", json={**body, "memory_key": "original"})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text
    out = await _list(client, me, known_as_of=held_at, prefix="copy")
    entry = out["entries"][0]
    assert (entry["verdict"], entry["withheld"], entry["value"]) == ("value", "refused", None)
    assert entry["content_sha256"] == "" and entry["tags"] == [] and secret not in str(out)
    cut = await _list(client, me, known_as_of=held_at, prefix="copy", fields=["value"])
    assert cut["entries"][0] == {
        "memory_key": "copy",
        "sensitivity": "",
        "said_by": "",
        "stage": "",
        "verdict": "value",
        "withheld": "refused",
        "since": "changed",
        "value": None,
    }


async def test_list_refused_value_withheld_on_a_page_of_many_users(client, me) -> None:
    """A page whose keys lie under more users than one statement sizes still withholds
    the text one of them deleted, and serves the same text under a user who did not
    delete it: the deletion is that user's."""
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    users = [f"user-{n:02d}" for n in range(12)]
    deleter, keeper = users[9], users[3]

    async def write(user: str, key: str, value: str) -> None:
        r = await client.post(
            "/v1/memory.set", json={**body, "user_id": user, "memory_key": key, "value": value}
        )
        assert r.status_code == 200, r.text

    for user in users:
        held = secret if user in (deleter, keeper) else f"a note of {user}"
        await write(user, "copy", held)
    k = datetime.now(UTC)
    for user in users:
        await write(user, "copy", f"replaced by {user}")
    await write(deleter, "original", secret)
    wide = {"user_id": "*", "prefix": "copy", "known_as_of": k}
    served = await _list(client, me, **wide)
    assert [e["user_id"] for e in served["entries"]] == users
    assert [e["value"] == secret for e in served["entries"]] == [
        user in (deleter, keeper) for user in users
    ]
    r = await client.post(
        "/v1/memory.delete", json={**body, "user_id": deleter, "memory_key": "original"}
    )
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text
    out = await _list(client, me, **wide)
    by_user = {e["user_id"]: e for e in out["entries"]}
    assert list(by_user) == users
    assert (by_user[deleter]["withheld"], by_user[deleter]["value"]) == ("refused", None)
    assert by_user[keeper]["value"] == secret and not by_user[keeper].get("withheld")
    assert [u for u, e in by_user.items() if e.get("withheld")] == [deleter]


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
async def test_list_during_running_erasure_drops_scope(
    client, me, ch_client, scope_type: str
) -> None:
    """While an erasure that may reach the rows is unfinished the list drops them: a
    namespace erasure empties the page, a user erasure drops the user's entries and
    every entry a consolidation wrote."""
    now = _now()
    k = now - timedelta(hours=2)
    t = now - timedelta(hours=3)
    _put(ch_client, me, "theirs", "being erased", t, user_id="alice")
    _put(ch_client, me, "merged", "from several users", t, tags=["consolidated"])
    _put(ch_client, me, "other", "someone else's", t)
    wide = {"user_id": "*", "known_as_of": k}
    assert _keys(await _list(client, me, **wide)) == ["merged", "other", "theirs"]
    value = "alice" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        during = await _list(client, me, **wide)
        assert _keys(during) == (["other"] if scope_type == "user_id" else [])
        assert "being erased" not in str(during) and "from several users" not in str(during)
        assert during["coverage"]["gaps"] == []
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)


async def test_list_user_erasure_then_read_before_it(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """After a user erasure, a list at a time before it holds nothing of the user: the
    page is the one a namespace that never held the user's key answers."""
    now = _now()
    k = now - timedelta(hours=2)
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _put(ch_client, me, "theirs", "alice's note", now - timedelta(hours=3), user_id=user)
    _put(ch_client, me, "other", "bob's note", now - timedelta(hours=3), user_id="bob")
    wide = {"user_id": "*", "known_as_of": k}
    assert _keys(await _list(client, me, **wide)) == ["theirs", "other"]  # by user, then key
    r = await _post(
        admin,
        "erasure.request",
        {"org": me["org"], "scope_type": "user_id", "scope_value": user, "requester": "o@l.test"},
    )
    assert r.status_code == 200, r.text
    out = await _list(client, me, **wide)
    assert _keys(out) == ["other"] and "alice's note" not in str(out)
    assert out["coverage"]["gaps"] == [] and out["next_cursor"] is None
    own = await _list(client, me, user_id=user, known_as_of=k)
    assert own["entries"] == [] and own["coverage"]["gaps"] == []
    # The same page as for a user who never wrote, coverage included.
    assert own == await _list(client, me, user_id=f"never-{uuid.uuid4().hex[:6]}", known_as_of=k)


@pytest.mark.parametrize("listed", [False, True])
async def test_list_namespace_erasure_then_read_before_it(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
    listed: bool,
) -> None:
    """After a namespace erasure, a list at a time before it is empty, as a single
    namespace or a list, and names no gap."""
    now = _now()
    k = now - timedelta(hours=2)
    _put(ch_client, me, "k", "erased with the namespace", now - timedelta(hours=3))
    assert _keys(await _list(client, me, known_as_of=k)) == ["k"]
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
    for fields in ({"known_as_of": k}, {"as_of": k}, {"known_as_of": k, "user_id": "*"}):
        out = await _list(client, me, **fields)
        assert out["entries"] == [] and out["next_cursor"] is None, out
        assert "erased with the namespace" not in str(out)
        assert not {g["reason"] for g in out["coverage"]["gaps"]} & {"pending", "retention_window"}


async def test_list_tombstone_mode_erasure_drops_key(client, me, ch_client) -> None:
    """An erasure that stamps the head in place leaves the history's row unmarked: the
    key is dropped from the page and counted under no gap, not served from the history."""
    now = _now()
    k = now - timedelta(hours=2)
    _put(ch_client, me, "erased", "must not return", now - timedelta(hours=3))
    _put(ch_client, me, "kept", "still held", now - timedelta(hours=3))
    assert _keys(await _list(client, me, known_as_of=k)) == ["erased", "kept"]
    _stamp_head_deleted(ch_client, me, "erased")
    for fields in ({"known_as_of": k}, {"as_of": k}):
        out = await _list(client, me, **fields)
        assert _keys(out) == ["kept"] and "must not return" not in str(out)
        assert [g for g in out["coverage"]["gaps"] if g["reason"] != "date_not_stated"] == []
    # The dropped key takes no place on a page: the first page holds the key after it.
    first = await _list(client, me, known_as_of=k, limit=1)
    assert _keys(first) == ["kept"] and first["next_cursor"] is None


def _comparable(out: dict[str, Any], me: dict[str, str]) -> dict[str, Any]:
    """A page as two scopes can be compared on it: every field, with the org's name
    taken out and the cursor, which is sealed for its own scope, as its presence."""
    page = json.loads(json.dumps(out).replace(me["org"], "<org>"))
    return page | {"next_cursor": page["next_cursor"] is not None}


async def _every_page(
    client: httpx.AsyncClient, me: dict[str, str], **fields: Any
) -> list[dict[str, Any]]:
    """Each page of one list, in order, as `_comparable` gives it."""
    pages: list[dict[str, Any]] = []
    cursor = None
    for _ in range(20):
        out = await _list(client, me, **fields, **({"cursor": cursor} if cursor else {}))
        pages.append(_comparable(out, me))
        cursor = out["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("the cursor never ended")


# Where the dropped key lies among the live keys of the prefix, by the user it is under:
# keys are listed by user first.
_DROPPED_UNDER = {"first": "u1", "middle": "u5", "last": "u9"}


@pytest.mark.parametrize("where", sorted(_DROPPED_UNDER))
@pytest.mark.parametrize("by", ["fence", "fence_other_spelling", "head"])
async def test_a_dropped_key_answers_as_a_scope_that_never_held_it(
    control_plane_url, mint_test_token, client, me, ch_client, where: str, by: str
) -> None:
    """Two scopes hold the same live keys under a prefix, and one of them also holds a
    key that is dropped: by the fence of its user's erasure, named as the rows spell
    the user or in another case, or by the head check after an erasure stamped the
    head in place. Every page of the two lists is equal, field for field: the entries,
    the counts, the coverage, whether a cursor is present, and the pages after it,
    with a limit of one and a larger one, about the record and about a world time. A
    dropped key that took a place on a page would leave a page short or a cursor
    before an empty page, which names the key to a caller who narrows the prefix."""
    twin = minted_identity(mint_test_token, "past-list")
    now = _now()
    k = now - timedelta(hours=2)
    at = now - timedelta(hours=3)
    for user in ("u2", "u4", "u6", "u8"):
        for scope in (me, twin):
            fields = {"user_id": user, "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, user))}
            _put(ch_client, scope, f"ab/{user}", f"note of {user}", at, valid_at=at, **fields)
    user = _DROPPED_UNDER[where]
    _put(ch_client, me, "ab/dropped", "must not return", at, valid_at=at, user_id=user)
    wide = {"user_id": "*", "prefix": "ab", "known_as_of": k}
    assert user in [e["user_id"] for e in (await _list(client, me, **wide))["entries"]]
    erasure_id = None
    if by == "head":
        _stamp_head_deleted(ch_client, me, "ab/dropped")
    else:
        named = user if by == "fence" else user.upper()
        erasure_id = _ledger_row(ch_client, me, "user_id", named, "in_progress")
    try:
        async with httpx.AsyncClient(
            base_url=control_plane_url,
            headers={"Authorization": f"Bearer {twin['token']}"},
            timeout=60,
        ) as other:
            for limit in (1, 3):
                for fields in (wide, {**wide, "as_of": k}):
                    held = await _every_page(client, me, limit=limit, **fields)
                    never = await _every_page(other, twin, limit=limit, **fields)
                    assert held == never, (limit, fields)
                    assert [len(page["entries"]) for page in held] == (
                        [1, 1, 1, 1] if limit == 1 else [3, 1]
                    )
                    assert "must not return" not in str(held)
    finally:
        if erasure_id is not None:
            _ledger_version(ch_client, me, erasure_id, "user_id", named, "completed", 2)


async def test_list_no_head_no_history(client, me, ch_client) -> None:
    """A key with no head (purged, or removed by a retention TTL) is not listed from the
    history it left, and neither is one whose history lags its head."""
    now = _now()
    t = now - timedelta(hours=3)
    _put_history_only(ch_client, me, "purged", "left in history", t)
    _put(ch_client, me, "kept", "still held", t)
    v = _put(ch_client, me, "behind", "first", t)
    v2 = _put(ch_client, me, "behind", "second", now - timedelta(hours=1), created_at=t)
    _drop_history(ch_client, me, "behind", v2)
    out = await _list(client, me, known_as_of=now - timedelta(hours=2))
    assert _keys(out) == ["kept"] and "left in history" not in str(out) and v
    assert out["coverage"]["gaps"] == [{"kind": "memory", "reason": "pending", "count": 1}]


async def test_list_retention_window_hides_keys_and_names_window(client, me, ch_client) -> None:
    """A key whose window has passed is not listed whatever the history holds, a head
    its writer keeps with a later expiry included, and the page counts both under the
    window, never under `pending`."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    old = now - timedelta(days=60)
    _put(ch_client, me, "old", "past its window", old)
    _put(ch_client, me, "kept", "kept by its expiry", old, expires_at=now + timedelta(days=30))
    _put(ch_client, me, "young", "inside the window", now - timedelta(days=2))
    out = await _list(client, me, known_as_of=now - timedelta(days=1))
    assert _keys(out) == ["young"] and "past its window" not in str(out)
    cov = out["coverage"]
    assert cov["retention_days"] == 30
    assert cov["gaps"] == [{"kind": "memory", "reason": "retention_window", "count": 2}]


async def test_list_settle_window_marks_pending(client, me, ch_client) -> None:
    """A record time inside the settle window lists what is held and says writes may
    still arrive; one that defaulted to now is settled."""
    now = _now()
    written = now - timedelta(hours=1)
    _put(ch_client, me, "k", "text", written, valid_at=written)
    recent = await _list(client, me, known_as_of=now)
    assert _keys(recent) == ["k"]
    assert recent["coverage"]["precision"]["settled"] is False
    assert {"kind": "memory", "reason": "pending", "count": None} in recent["coverage"]["gaps"]
    world = await _list(client, me, as_of=now)
    assert world["coverage"]["precision"]["settled"] is True and world["coverage"]["complete"]


async def test_a_later_page_is_settled_as_the_first_page_was(client, me, ch_client) -> None:
    """With `as_of` alone the first page reads at its own now, and the page after it
    reads that instant moments later: its coverage is the first page's, complete and
    settled. A record time the request names inside the settle window says writes may
    still arrive on both pages."""
    now = _now()
    written = now - timedelta(hours=1)
    for i in range(4):
        _put(ch_client, me, f"k{i}", f"text {i}", written, valid_at=written)
    pending = {"kind": "memory", "reason": "pending", "count": None}
    for fields, settled in (({"as_of": now}, True), ({"known_as_of": now}, False)):
        first = await _list(client, me, limit=2, **fields)
        assert _keys(first) == ["k0", "k1"] and first["next_cursor"], fields
        later = await _list(client, me, limit=2, cursor=first["next_cursor"], **fields)
        assert _keys(later) == ["k2", "k3"], fields
        assert later["coverage"] == first["coverage"], fields
        cov = later["coverage"]
        assert (cov["complete"], cov["precision"]["settled"]) == (settled, settled), fields
        assert (pending in cov["gaps"]) is not settled, fields


async def test_a_record_time_before_the_history_is_an_empty_page_with_the_gap(
    client, me, ch_client
) -> None:
    now = _now()
    _put(ch_client, me, "k", "text", now - timedelta(hours=1))
    out = await _list(client, me, known_as_of=now - timedelta(days=3))
    assert out["entries"] == [] and out["next_cursor"] is None
    assert out["coverage"]["gaps"] == [
        {"kind": "memory", "reason": "before_retained_history", "count": None}
    ]
    empty = await _list(client, {**me, "namespace": "never-written"}, known_as_of=now)
    assert empty["entries"] == [] and empty["coverage"]["namespace"] == "never-written"


# ---------------------------------------------------------------- what the list leaves


async def test_list_writes_nothing(client, me, ch_client) -> None:
    """A list of the past touches no row: no insert into the memory, vector or usage
    tables under the request's tag, and the recall count is unchanged."""
    now = _now()
    _put(ch_client, me, "k", "read only", now - timedelta(hours=3))
    r = await _call(client, me, known_as_of=now - timedelta(hours=2))
    assert r.status_code == 200 and _keys(r.json()) == ["k"], r.text
    request_id = r.headers["X-Request-Id"]
    await asyncio.sleep(1.5)  # a deferred write of the request would have been sent by now
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    logged = ch_client.query(
        "SELECT query_kind, query FROM system.query_log WHERE type = 'QueryFinish'"
        " AND position(log_comment, {rid:String}) > 0",
        parameters={"rid": request_id},
    ).result_rows
    assert logged, "the request's statements are tagged with its id"
    writes = [
        q
        for kind, q in logged
        if kind == "Insert"
        and any(t in q for t in ("loom.memory ", "loom.memory_embeddings", "loom.memory_usage"))
    ]
    assert writes == []
    counts = ch_client.query(
        "SELECT count(), max(recall_count) FROM loom.memory WHERE org = {org:String}",
        parameters={"org": me["org"]},
    ).result_rows[0]
    assert tuple(counts) == (1, 0)
    usage = ch_client.query(
        "SELECT count() FROM loom.memory_usage_events WHERE org = {org:String}",
        parameters={"org": me["org"]},
    ).result_rows[0][0]
    assert usage == 0


async def test_list_without_time_field_shape_unchanged(client, me, ch_client) -> None:
    """A list with no time field carries no coverage, no cursor and no item field: its
    answer and its entries keep the fields they had."""
    now = _now()
    _put(ch_client, me, "k", "text", now - timedelta(hours=1))
    out = await _list(client, me)
    assert not {"coverage", "next_cursor"} & set(out)
    entry = out["entries"][0]
    assert not (PAST_FIELDS | {"actor", "source_class", "valid_to"}) & set(entry), entry
    assert entry["value"] == "text" and out["total"] == 1
    # It is today's read: its statements read the head table and none reads the history.
    r = await _call(client, me)
    assert r.status_code == 200, r.text
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    sent = [
        str(q)
        for (q,) in ch_client.query(
            "SELECT query FROM system.query_log WHERE type = 'QueryFinish'"
            " AND query_kind = 'Select' AND position(log_comment, {rid:String}) > 0",
            parameters={"rid": r.headers["X-Request-Id"]},
        ).result_rows
    ]
    assert any("FROM loom.memory FINAL" in q for q in sent), sent
    assert not [q for q in sent if "loom.memory_versions" in q], sent


async def test_two_servers_page_one_export(client, me, ch_client) -> None:
    """Two server processes on one store serve alternate pages of one export: the
    cursor is the whole state of an export, so the union is the one a single server
    gives, with no key repeated or skipped and one record time on every page."""
    from tests.integration._spawn import loom_server

    now = _now()
    base = now - timedelta(hours=3)
    for i in range(7):
        _put(ch_client, me, f"k{i}", f"text {i}", base + timedelta(minutes=i))
    # No record time is sent: every page reads the one the first page's server chose.
    one, _ = await _export(client, me, limit=2, as_of=now)
    env = {"LOOM_BACKGROUND_WORKERS": "off", "LOOM_INSTANCE_LABEL": "it:past-list-second"}
    with loom_server("past-list-second", env) as other:
        async with httpx.AsyncClient(
            base_url=other, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
        ) as second:
            entries: list[dict[str, Any]] = []
            instants: set[str] = set()
            cursor = None
            for page in range(20):
                server = (client, second)[page % 2]
                out = await _list(
                    server, me, limit=2, as_of=now, **({"cursor": cursor} if cursor else {})
                )
                entries += out["entries"]
                instants.add(out["coverage"]["known_as_of"])
                cursor = out["next_cursor"]
                if cursor is None:
                    break
    assert cursor is None and page >= 3, "the export crossed both servers"
    assert len(instants) == 1, instants
    assert [e["memory_key"] for e in entries] == [f"k{i}" for i in range(7)]
    drop = ("recorded_at",)  # nothing differs: the versions served are the same rows
    assert entries == one or [{k: v for k, v in e.items() if k not in drop} for e in entries] == [
        {k: v for k, v in e.items() if k not in drop} for e in one
    ]


async def test_a_head_version_whose_rows_differ_is_judged_as_a_read_of_the_key(
    client, me, ch_client
) -> None:
    """Two rows of the history share a key and a version and differ in status. The list
    serves the key exactly when the status a read of the key answers with is one the
    list serves, and counts the key under `below_precision`; a list that tested either
    row alone would list a row the read does not serve, or drop one it does."""
    now = _now()
    t = now - timedelta(hours=3)
    k = now - timedelta(hours=2)
    _put_history_only(ch_client, me, "twice", "kept", t)
    _put(ch_client, me, "twice", "kept", t, status="superseded")
    _put(ch_client, me, "once", "kept", t)
    r = await client.post(
        "/v1/memory.get", json={**_body(me, known_as_of=k), "memory_key": "twice"}
    )
    assert r.status_code == 200, r.text
    read_status = r.json()["status"]
    assert read_status in ("active", "superseded")

    def rows_held() -> int:
        # Without FINAL: a merge folds the two rows into the one a read serves.
        return int(
            ch_client.query(
                "SELECT count() FROM loom.memory_versions WHERE org = {org:String}"
                " AND memory_key = 'twice'",
                parameters={"org": me["org"]},
            ).result_rows[0][0]
        )

    gap = {"kind": "memory", "reason": "below_precision", "count": 1}
    before = rows_held()
    out = await _list(client, me, known_as_of=k)
    assert _keys(out) == (["once", "twice"] if read_status == "active" else ["once"])
    if before == rows_held():
        assert out["coverage"]["gaps"] == ([gap] if before == 2 else []), before
    every = await _list(client, me, known_as_of=k, include_superseded=True)
    assert [(e["memory_key"], e["status"]) for e in every["entries"]] == [
        ("once", "active"),
        ("twice", read_status),
    ]
