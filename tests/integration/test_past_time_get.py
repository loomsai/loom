"""memory.get, memory.get_by_id and memory.bulk_get at a past record time and about a
world time, end to end against the running control plane.

A read with a time field answers from the key's version history with a verdict and a
coverage block. Versions are written straight into `loom.memory` with stamps hours in the
past (the history view copies them), so the instants asked lie outside the settle
window and every answer is final.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity

AGENT = "writer"
# Only an answer for another time carries these.
PAST_FIELDS = {
    "verdict",
    "coverage",
    "recorded_at",
    "valid_from",
    "valid_basis",
    "since",
    "superseded_at",
    "status_dated",
    "redacted_at",
    "redaction_reason",
    "withheld",
}


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _stamp(at: datetime) -> int:
    """The version stamp of a write at `at`: epoch nanoseconds."""
    delta = at - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _memory_id(me: dict[str, str], key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{me['org']}/{me['namespace']}/{key}"))


def _row(me: dict[str, str], key: str, text: str, at: datetime, **fields: Any) -> dict[str, Any]:
    return {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": _memory_id(me, key),
        "memory_type": "semantic",
        "value": text,
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "version": _stamp(at),
        "created_at": at,
        "updated_at": at,
        "actor": "human:first-writer",
        "source_class": "asserted",
        **fields,
    }


def _put(ch: Any, me: dict[str, str], key: str, text: str, at: datetime, **fields: Any) -> int:
    """Write one version of `key` stamped `at`: the head, and through the history view
    its version row. Returns the version."""
    row = _row(me, key, text, at, **fields)
    ch.insert("loom.memory", [list(row.values())], column_names=list(row))
    return int(row["version"])


def _put_history_only(
    ch: Any, me: dict[str, str], key: str, text: str, at: datetime, **fields: Any
) -> int:
    """A version the history holds with no head: what a purge or a retention TTL leaves."""
    row = _row(me, key, text, at, **fields)
    ch.insert("loom.memory_versions", [list(row.values())], column_names=list(row))
    return int(row["version"])


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-get")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


async def _post(client: httpx.AsyncClient, op: str, body: dict[str, Any]) -> httpx.Response:
    return await client.post(f"/v1/{op}", json=body)


async def _get(
    client: httpx.AsyncClient, me: dict[str, str], key: str, **fields: Any
) -> dict[str, Any]:
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": key}
    r = await _post(client, "memory.get", {**body, **_wire(fields)})
    assert r.status_code == 200, r.text
    return dict(r.json())


def _wire(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in fields.items()}


async def _never_existed(
    client: httpx.AsyncClient, me: dict[str, str], **fields: Any
) -> dict[str, Any]:
    """The answer of a key the namespace never held, at the same instants."""
    return await _get(client, me, f"never-{uuid.uuid4().hex[:8]}", **fields)


def _register(ch: Any, me: dict[str, str], *, retention_days: int, age_days: int) -> None:
    """The namespace's directory row, registered `age_days` ago with a retention window."""
    ch.command(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, retention_days, created_at,"
        " updated_at) SELECT {org:String}, {ns:String}, 'owner@loom.test', {days:UInt16},"
        " now() - INTERVAL {age:UInt32} DAY, now()",
        parameters={
            "org": me["org"],
            "ns": me["namespace"],
            "days": retention_days,
            "age": age_days,
        },
    )


# ---------------------------------------------------------------- the record time


async def test_get_at_record_time_returns_text_of_then(client, me, ch_client) -> None:
    """A read at K serves the text, writer and class of the version held at K. On a
    build that filters today's head it returns the later text."""
    now = _now()
    v1 = _put(ch_client, me, "plan", "ship on Tuesday", now - timedelta(hours=3))
    _put(
        ch_client,
        me,
        "plan",
        "ship on Friday",
        now - timedelta(hours=1),
        created_at=now - timedelta(hours=3),
        actor="process:second-writer",
        source_class="derived",
    )
    out = await _get(client, me, "plan", known_as_of=now - timedelta(hours=2))
    assert out["found"] is True and out["verdict"] == "value"
    assert out["value"] == "ship on Tuesday"
    assert out["actor"] == "human:first-writer" and out["source_class"] == "asserted"
    assert out["version"] == v1 and out["since"] == "changed"
    assert out["recorded_at"].startswith((now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S"))
    assert out["superseded_at"].startswith((now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"))
    cov = out["coverage"]
    assert cov["clock"] == "record" and cov["complete"] is True and cov["gaps"] == []
    assert cov["kinds"] == [
        {
            "kind": "memory",
            "level": "exact",
            "retained_from": None,  # reported only with LOOM_PAST_TIME_RETAINED_FROM
            "reason": None,
        },
        # A read by key returns no shared copy, with a time field as without one.
        {
            "kind": "shared",
            "level": "none",
            "retained_from": None,
            "reason": "this op reads no shared copy",
        },
    ]
    assert cov["todays"] == ["access"] and cov["namespace"] == me["namespace"]
    today = await _get(client, me, "plan")
    assert today["value"] == "ship on Friday"


async def test_a_record_time_before_the_namespaces_history_lists_the_gap(
    client, me, ch_client
) -> None:
    """A record time older than every version the namespace holds is before retained
    history: the answer says so. A namespace that holds nothing lists no such gap."""
    now = _now()
    before = {"kind": "memory", "reason": "before_retained_history", "count": None}
    empty = await _never_existed(client, me, known_as_of=now - timedelta(hours=10))
    assert before not in empty["coverage"]["gaps"] and empty["coverage"]["complete"] is True
    _put(ch_client, me, "plan", "ship on Tuesday", now - timedelta(hours=3))
    early = await _get(client, me, "plan", known_as_of=now - timedelta(hours=10))
    assert (early["found"], early["verdict"]) == (False, "no_recorded_assertion")
    assert early["coverage"]["gaps"] == [before] and early["coverage"]["complete"] is False
    assert early["coverage"]["kinds"][0]["retained_from"] is None
    later = await _get(client, me, "plan", known_as_of=now - timedelta(hours=2))
    assert later["value"] == "ship on Tuesday" and later["coverage"]["gaps"] == []


async def test_as_of_reads_history_not_head(client, me, ch_client) -> None:
    """A world-time question is answered by the version whose content held then, not by
    today's text filtered on its dates."""
    now = _now()
    _put(
        ch_client,
        me,
        "office",
        "Berlin",
        now - timedelta(hours=3),
        valid_at=datetime(2020, 1, 1, tzinfo=UTC),
    )
    _put(
        ch_client,
        me,
        "office",
        "Lisbon",
        now - timedelta(hours=1),
        created_at=now - timedelta(hours=3),
        valid_at=datetime(2024, 1, 1, tzinfo=UTC),
    )
    out = await _get(client, me, "office", as_of=datetime(2022, 6, 1, tzinfo=UTC))
    assert out["verdict"] == "value" and out["value"] == "Berlin"
    assert out["valid_basis"] == "stated" and out["valid_from"].startswith("2020-01-01")
    cov = out["coverage"]
    assert cov["clock"] == "world" and cov["record_defaulted"] is True
    assert cov["valid_basis"] == {"stated": 1, "anchor": 0, "first_write": 0}
    later = await _get(client, me, "office", as_of=datetime(2025, 1, 1, tzinfo=UTC))
    assert later["value"] == "Lisbon" and later["since"] == "current"
    before = await _get(client, me, "office", as_of=datetime(2019, 1, 1, tzinfo=UTC))
    assert before["found"] is False and before["verdict"] == "no_recorded_assertion"


async def test_get_by_version_exact(client, me, ch_client) -> None:
    now = _now()
    v1 = _put(ch_client, me, "k", "one", now - timedelta(hours=3))
    v2 = _put(ch_client, me, "k", "two", now - timedelta(hours=2), created_at=now)
    for version, text, since in ((v1, "one", "changed"), (v2, "two", "current")):
        out = await _get(client, me, "k", version=version)
        assert (out["verdict"], out["value"], out["version"]) == ("value", text, version)
        assert out["since"] == since
    absent = await _get(client, me, "k", version=v1 + 1)
    assert absent["found"] is False and absent["verdict"] == "no_recorded_assertion"


async def test_version_with_known_as_of_refused(client, me) -> None:
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "k"}
    for extra in ({"known_as_of": _now().isoformat()}, {"as_of": "2024-01-01T00:00:00Z"}):
        r = await _post(client, "memory.get", {**body, "version": 5, **extra})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "AS_OF_AMBIGUOUS", r.text
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    r = await _post(client, "memory.get", {**body, "known_as_of": future})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "KNOWN_AS_OF_IN_FUTURE", r.text


async def test_boundary_microsecond(client, me, ch_client) -> None:
    """K at a version's recorded time returns it; one microsecond earlier returns the
    one before."""
    now = _now()
    first = now - timedelta(hours=3)
    second = now - timedelta(hours=2, microseconds=-250_000)
    _put(ch_client, me, "k", "before", first)
    _put(ch_client, me, "k", "at", second, created_at=first)
    at = await _get(client, me, "k", known_as_of=second)
    assert at["value"] == "at"
    earlier = await _get(client, me, "k", known_as_of=second - timedelta(microseconds=1))
    assert earlier["value"] == "before"


async def test_each_verdict(client, me, ch_client) -> None:
    """Each reason nothing is served has its own verdict: none is a bare not-found."""
    now = _now()
    old, k = now - timedelta(hours=3), now - timedelta(hours=2)
    _put(ch_client, me, "written-later", "text", now - timedelta(hours=1))
    out = await _get(client, me, "written-later", known_as_of=k)
    assert (out["found"], out["verdict"]) == (False, "no_recorded_assertion")

    _put(ch_client, me, "retired", "old plan", old, status="superseded")
    out = await _get(client, me, "retired", as_of=now - timedelta(hours=1))
    assert (out["found"], out["verdict"], out["status"]) == (False, "withdrawn", "superseded")
    assert "value" not in out or out["value"] is None

    _put(
        ch_client,
        me,
        "lease",
        "until 2021",
        old,
        valid_at=datetime(2020, 1, 1, tzinfo=UTC),
        valid_to=datetime(2021, 1, 1, tzinfo=UTC),
    )
    out = await _get(client, me, "lease", as_of=datetime(2022, 1, 1, tzinfo=UTC))
    assert (out["found"], out["verdict"]) == (False, "ended")

    _put(ch_client, me, "scrubbed", "", old, redacted_at=old, redaction_reason="leak")
    out = await _get(client, me, "scrubbed", known_as_of=k)
    assert (out["found"], out["verdict"]) == (True, "redacted")
    assert out["redaction_reason"] == "leak" and out["value"] is None

    out = await _get(client, me, "no-such-key", known_as_of=datetime.now(UTC))
    assert (out["found"], out["verdict"]) == (False, "pending")
    assert out["coverage"]["precision"]["settled"] is False


async def test_settle_window_answers_pending(client, me) -> None:
    """A record time one second ago is inside the settle window: a key with no version
    answers `pending`, and the coverage says the instants are not settled."""
    out = await _get(client, me, "nothing", known_as_of=datetime.now(UTC) - timedelta(seconds=1))
    assert out["verdict"] == "pending" and out["found"] is False
    cov = out["coverage"]
    assert cov["precision"]["settled"] is False and cov["complete"] is False
    assert {"kind": "memory", "reason": "pending", "count": None} in cov["gaps"]


async def test_redacted_version_is_marker_no_neighbour(client, me, ch_client) -> None:
    """A redacted version answers with its marker, never with the text of the version
    before or after it."""
    now = _now()
    t1, t2, t3 = (now - timedelta(hours=h) for h in (4, 3, 2))
    _put(ch_client, me, "k", "older text", t1)
    v2 = _put(ch_client, me, "k", "", t2, created_at=t1, redacted_at=t2, redaction_reason="pii")
    _put(ch_client, me, "k", "newer text", t3, created_at=t1)
    out = await _get(client, me, "k", known_as_of=t2 + timedelta(minutes=10))
    assert (out["found"], out["verdict"], out["version"]) == (True, "redacted", v2)
    assert out["value"] is None and out["content_sha256"] == ""
    assert out["redaction_reason"] == "pii" and out["redacted_at"] is not None


async def test_anonymized_expiry_marks_earlier_versions(client, me, ch_client) -> None:
    """An expiry that anonymized a key redacts every version at or below it."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    v1 = _put(ch_client, me, "k", "a private note", t1)
    _put(
        ch_client,
        me,
        "k",
        "",
        t2,
        created_at=t1,
        redacted_at=t2,
        redaction_reason="expired:anonymize",
    )
    for fields in ({"known_as_of": t1 + timedelta(minutes=30)}, {"version": v1}):
        out = await _get(client, me, "k", **fields)
        assert (out["found"], out["verdict"]) == (True, "redacted"), out
        assert out["value"] is None and "a private note" not in str(out)


async def test_deleted_since_readable_by_address_marked(client, me, ch_client) -> None:
    """A version of a key deleted since is read by its address and says so."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    v1 = _put(ch_client, me, "k", "kept in history", t1)
    _put(ch_client, me, "k", "kept in history", t2, created_at=t1, tombstoned_at=t2)
    out = await _get(client, me, "k", version=v1)
    assert (out["verdict"], out["value"], out["since"]) == ("value", "kept in history", "deleted")
    at_then = await _get(client, me, "k", known_as_of=t1 + timedelta(minutes=30))
    assert (at_then["value"], at_then["since"]) == ("kept in history", "deleted")
    after = await _get(client, me, "k", known_as_of=t2 + timedelta(minutes=30))
    assert (after["found"], after["verdict"]) == (False, "no_recorded_assertion")


# ---------------------------------------------------------------- content that is gone


async def test_no_head_no_history(client, me, ch_client) -> None:
    """A key whose head is gone serves no history: it answers as one that never existed."""
    now = _now()
    k = now - timedelta(hours=2)
    _put(ch_client, me, "anchor", "x", now - timedelta(hours=5))
    version = _put_history_only(ch_client, me, "purged", "gone", now - timedelta(hours=3))
    assert await _get(client, me, "purged", known_as_of=k) == await _never_existed(
        client, me, known_as_of=k
    )
    exact = await _get(client, me, "purged", version=version)
    assert exact["found"] is False and "gone" not in str(exact)


async def test_tombstone_mode_erasure_drops_key(client, me, ch_client) -> None:
    """An erasure that stamps the head in place leaves the history's row unmarked: the
    key is dropped, not served from the history."""
    now = _now()
    k = now - timedelta(hours=2)
    version = _put(ch_client, me, "erased", "must not return", now - timedelta(hours=3))
    _stamp_head_deleted(ch_client, me, "erased")
    assert await _get(client, me, "erased", known_as_of=k) == await _never_existed(
        client, me, known_as_of=k
    )
    exact = await _get(client, me, "erased", version=version)
    assert exact["found"] is False and "must not return" not in str(exact)
    history = await _post(
        client,
        "memory.history",
        {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "erased"},
    )
    assert history.status_code == 200 and history.json()["rows"] == []


def _stamp_head_deleted(ch: Any, me: dict[str, str], key: str) -> None:
    """Stamp the head of `key` deleted in place, as a tombstone-mode erasure does."""
    ch.command(
        "ALTER TABLE loom.memory UPDATE tombstoned_at = now() WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {key:String}"
        " SETTINGS mutations_sync = 2",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key},
    )


def _drop_history(ch: Any, me: dict[str, str], key: str, version: int | None = None) -> None:
    """Remove the history's rows of `key`: all of them, or the one at `version`."""
    only = "" if version is None else " AND version = {v:UInt64}"
    ch.command(
        "ALTER TABLE loom.memory_versions DELETE WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {key:String}"
        f"{only} SETTINGS mutations_sync = 2",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key, "v": version or 0},
    )


async def _assert_dropped(
    client: httpx.AsyncClient, me: dict[str, str], key: str, versions: list[int], texts: list[str]
) -> None:
    """Every read of `key` at another time answers as for a key that never existed, and
    `memory.history` lists no revision of it."""
    k = _now() - timedelta(hours=1)
    address = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    assert await _get(client, me, key, known_as_of=k) == await _never_existed(
        client, me, known_as_of=k
    )
    for version in versions:
        exact = await _get(client, me, key, version=version)
        assert exact == await _never_existed(client, me, version=version)
        assert (exact["found"], exact["verdict"]) == (False, "no_recorded_assertion"), exact
    bulk = await _post(
        client, "memory.bulk_get", {**address, "memory_keys": [key], "known_as_of": k.isoformat()}
    )
    assert bulk.status_code == 200, bulk.text
    entry = bulk.json()["results"][key]
    assert (entry["found"], entry["verdict"]) == (False, "no_recorded_assertion"), entry
    assert not any(g["reason"] == "pending" for g in bulk.json()["coverage"]["gaps"])
    assert not any(text in bulk.text for text in texts)
    by_id = await _by_id(client, me, _memory_id(me, key), known_as_of=k)
    assert by_id == await _by_id(client, me, str(uuid.uuid4()), known_as_of=k)
    history = await _post(client, "memory.history", {**address, "memory_key": key})
    assert history.status_code == 200, history.text
    assert history.json()["rows"] == []


async def test_erased_head_with_no_history_drops_key(client, me, ch_client) -> None:
    """What a finished tombstone-mode erasure leaves: the head stamped deleted in place
    and no history row of the key. The key answers as one that never existed, on every
    retry, and `memory.history` does not list the stamped head."""
    now = _now()
    version = _put(ch_client, me, "erased", "must not return", now - timedelta(hours=3))
    _drop_history(ch_client, me, "erased")
    _stamp_head_deleted(ch_client, me, "erased")
    await _assert_dropped(client, me, "erased", [version], ["must not return"])


async def test_erased_head_above_its_history_drops_key(client, me, ch_client) -> None:
    """A head stamped deleted in place whose own version the history does not hold: the
    key is dropped, and neither the head's text nor an older version's is served."""
    now = _now()
    t1, t2 = now - timedelta(hours=3), now - timedelta(hours=2)
    v1 = _put(ch_client, me, "k", "older text", t1)
    v2 = _put(ch_client, me, "k", "newest text", t2, created_at=t1)
    _drop_history(ch_client, me, "k", v2)
    _stamp_head_deleted(ch_client, me, "k")
    await _assert_dropped(client, me, "k", [v1, v2], ["older text", "newest text"])


def _ledger_row(ch: Any, me: dict[str, str], scope_type: str, value: str, status: str) -> str:
    erasure_id = str(uuid.uuid4())
    _ledger_version(ch, me, erasure_id, scope_type, value, status, 1)
    return erasure_id


def _ledger_version(
    ch: Any, me: dict[str, str], erasure_id: str, scope_type: str, value: str, status: str, v: int
) -> None:
    done = "now() - INTERVAL 1 HOUR" if status == "completed" else "NULL"
    ch.command(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status,"
        " requested_at, completed_at, version) SELECT {id:UUID}, {org:String}, {t:String},"
        f" {{v:String}}, 'ops@loom.test', {{s:String}}, now() - INTERVAL 2 HOUR, {done}, {{n:UInt64}}",
        parameters={
            "id": erasure_id,
            "org": me["org"],
            "t": scope_type,
            "v": value,
            "s": status,
            "n": v,
        },
    )


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
async def test_read_during_running_erasure_drops_scope(
    client, me, ch_client, scope_type: str
) -> None:
    """While an erasure that may reach the rows is unfinished, a read of the past drops
    them: the answer is that of a key that never existed."""
    now = _now()
    k = now - timedelta(hours=2)
    user = "alice" if scope_type == "user_id" else "-"
    _put(ch_client, me, "k", "being erased", now - timedelta(hours=3), user_id=user)
    body = {"user_id": user} if scope_type == "user_id" else {}
    before = await _get(client, me, "k", known_as_of=k, **body)
    assert before["value"] == "being erased"
    value = "alice" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        during = await _get(client, me, "k", known_as_of=k, **body)
        assert during == await _never_existed(client, me, known_as_of=k, **body)
        history = await _post(
            client,
            "memory.history",
            {
                "org": me["org"],
                "namespace": me["namespace"],
                "agent": AGENT,
                "memory_key": "k",
                **body,
            },
        )
        assert history.status_code == 200 and history.json()["rows"] == []
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)


@pytest.fixture
async def admin(control_plane_url: str, me: dict[str, str], mint_test_token: Any):
    token = mint_test_token(org=me["org"], namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as c:
        yield c


@pytest.mark.parametrize("listed", [False, True])
async def test_namespace_erasure_then_read_before_it(
    client, admin, me, ch_client, listed: bool
) -> None:
    """After a namespace erasure, a read at a time before it answers as for a key that
    never existed, as a single namespace or a list."""
    now = _now()
    k = now - timedelta(hours=2)
    _put(ch_client, me, "k", "erased with the namespace", now - timedelta(hours=3))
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
    out = await _get(client, me, "k", known_as_of=k)
    assert out == await _never_existed(client, me, known_as_of=k)
    assert "erased with the namespace" not in str(out)


async def test_user_erasure_then_read_before_it(client, admin, me, ch_client) -> None:
    now = _now()
    k = now - timedelta(hours=2)
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _put(ch_client, me, "k", "alice's note", now - timedelta(hours=3), user_id=user)
    _put(ch_client, me, "other", "bob's note", now - timedelta(hours=3), user_id="bob")
    r = await _post(
        admin,
        "erasure.request",
        {"org": me["org"], "scope_type": "user_id", "scope_value": user, "requester": "o@l.test"},
    )
    assert r.status_code == 200, r.text
    out = await _get(client, me, "k", known_as_of=k, user_id=user)
    assert out == await _never_existed(client, me, known_as_of=k, user_id=user)
    kept = await _get(client, me, "other", known_as_of=k, user_id="bob")
    # the fence drops nothing of another user once the erasure is past its margin, and
    # while it is inside it the row is bob's, not the erased user's
    assert kept["value"] == "bob's note"


# ---------------------------------------------------------------- the retention window


async def test_retention_window_hides_versions_and_names_window(client, me, ch_client) -> None:
    """A key whose window has passed is not served whatever the history still holds, and
    the answer names the window."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    first = now - timedelta(days=60)
    version = _put(ch_client, me, "old", "past its window", first)
    out = await _get(client, me, "old", known_as_of=now - timedelta(days=45))
    assert (out["found"], out["verdict"]) == (False, "not_retained"), out
    assert "past its window" not in str(out)
    cov = out["coverage"]
    assert cov["retention_days"] == 30
    assert {"kind": "memory", "reason": "retention_window", "count": None} in cov["gaps"]
    exact = await _get(client, me, "old", version=version)
    assert exact["verdict"] == "not_retained" and exact["found"] is False


async def test_window_gap_listed_for_a_recent_k_in_an_old_namespace(
    client, me, ch_client, mint_test_token, control_plane_url
) -> None:
    """A key first written before the window and revised inside it has left with its
    head. A read at a K inside the window answers as for a key that never existed and
    lists `retention_window`; a namespace younger than the window does not list it."""
    now = _now()
    k = now - timedelta(days=5)
    _register(ch_client, me, retention_days=30, age_days=400)
    _put_history_only(ch_client, me, "left", "v1", now - timedelta(days=60))
    _put_history_only(
        ch_client, me, "left", "v2", now - timedelta(days=10), created_at=now - timedelta(days=60)
    )
    out = await _get(client, me, "left", known_as_of=k)
    assert out == await _never_existed(client, me, known_as_of=k)
    assert out["verdict"] == "no_recorded_assertion"
    assert {"kind": "memory", "reason": "retention_window", "count": None} in out["coverage"][
        "gaps"
    ]

    young = minted_identity(mint_test_token, "past-young")
    _register(ch_client, young, retention_days=30, age_days=3)
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {young['token']}"},
        timeout=60,
    ) as c:
        fresh = await _get(c, young, "anything", known_as_of=now - timedelta(days=1))
    assert fresh["coverage"]["retention_days"] == 30
    assert all(g["reason"] != "retention_window" for g in fresh["coverage"]["gaps"])


async def test_head_kept_by_its_expiry_answers_not_retained_not_pending(
    client, me, ch_client
) -> None:
    """A head its writer keeps past the window with a later expiry answers
    `not_retained`: the versions of that life have left, whatever the head's expiry."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    _put(
        ch_client,
        me,
        "kept",
        "held by a later expiry",
        now - timedelta(days=60),
        expires_at=now + timedelta(days=90),
    )
    out = await _get(client, me, "kept", known_as_of=now - timedelta(days=45))
    assert (out["found"], out["verdict"]) == (False, "not_retained"), out
    reasons = [g["reason"] for g in out["coverage"]["gaps"]]
    assert "retention_window" in reasons and "pending" not in reasons


async def test_head_past_its_own_expiry_under_a_window_answers_not_retained(
    client, me, ch_client
) -> None:
    """Under a window the head leaves at its own expiry when it has one. A key written
    inside the window whose expiry has passed answers `not_retained` for a record time
    before the expiry, as it will once a merge removes the head."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    _put(
        ch_client,
        me,
        "lapsed",
        "expired inside the window",
        now - timedelta(days=2),
        expires_at=now - timedelta(days=1),
    )
    out = await _get(client, me, "lapsed", known_as_of=now - timedelta(hours=36))
    assert (out["found"], out["verdict"]) == (False, "not_retained"), out
    assert "expired inside the window" not in str(out)
    assert "retention_window" in [g["reason"] for g in out["coverage"]["gaps"]]


async def test_history_op_obeys_window(client, me, ch_client) -> None:
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    _put(ch_client, me, "old", "past its window", now - timedelta(days=60))
    _put(ch_client, me, "recent", "inside it", now - timedelta(days=2))
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    old = await _post(client, "memory.history", {**body, "memory_key": "old"})
    assert old.status_code == 200 and old.json()["rows"] == []
    recent = await _post(client, "memory.history", {**body, "memory_key": "recent"})
    assert [r["value"] for r in recent.json()["rows"]] == ["inside it"]


async def test_history_op_lists_no_version_of_an_earlier_life_the_window_removed(
    client, me, ch_client
) -> None:
    """A key deleted and written again holds an earlier life. Once the window has removed
    that life, a read of one of its versions serves nothing and `memory.history` lists
    the versions of the later life alone."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    old, born = now - timedelta(days=60), now - timedelta(days=2)
    gone = old + timedelta(hours=1)
    v1 = _put(ch_client, me, "reborn", "first life", old)
    v2 = _put(ch_client, me, "reborn", "first life", gone, created_at=old, tombstoned_at=gone)
    v3 = _put(ch_client, me, "reborn", "second life", born)
    revised = born + timedelta(hours=1)
    v4 = _put(ch_client, me, "reborn", "second life, revised", revised, created_at=born)
    for version in (v1, v2):
        exact = await _get(client, me, "reborn", version=version)
        assert (exact["found"], exact["verdict"]) == (False, "no_recorded_assertion"), exact
        assert "first life" not in str(exact)
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    history = await _post(client, "memory.history", {**body, "memory_key": "reborn"})
    assert history.status_code == 200, history.text
    rows = history.json()["rows"]
    assert [(r["version"], r["value"]) for r in rows] == [
        (v4, "second life, revised"),
        (v3, "second life"),
    ]
    assert "first life" not in history.text
    for row in rows:
        exact = await _get(client, me, "reborn", version=row["version"])
        assert row["value"] == exact["value"], (row, exact)


# ---------------------------------------------------------------- history, refusals, labels


async def test_history_op_withholds_what_get_by_version_withholds(client, me, ch_client) -> None:
    """memory.history returns a revision's text only where memory.get of that version
    would: for a key an expiry anonymized and for a redacted revision."""
    now = _now()
    t1, t2, t3 = (now - timedelta(hours=h) for h in (5, 4, 3))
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
    _put(ch_client, me, "scrub", "kept text", t1)
    _put(ch_client, me, "scrub", "", t2, created_at=t1, redacted_at=t2, redaction_reason="pii")
    _put(ch_client, me, "scrub", "head text", t3, created_at=t1)
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    for key in ("anon", "scrub"):
        r = await _post(client, "memory.history", {**body, "memory_key": key})
        assert r.status_code == 200, r.text
        rows = r.json()["rows"]
        assert len(rows) == 3, rows
        for row in rows:
            exact = await _get(client, me, key, version=row["version"])
            assert row["value"] == exact.get("value"), (key, row, exact)
    anon = (await _post(client, "memory.history", {**body, "memory_key": "anon"})).json()["rows"]
    assert all(r["value"] is None and r["redaction_reason"] == "expired:anonymize" for r in anon)
    assert all(r["content_sha256"] == "" for r in anon)


async def test_refused_value_withheld(client, me, ch_client) -> None:
    """A text its writer deleted is not returned by a read of the past of another key
    that held it, nor by memory.history."""
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    r = await _post(client, "memory.set", {**body, "memory_key": "copy", "value": secret})
    assert r.status_code == 200, r.text
    copy_version = r.json()["version"]
    r = await _post(client, "memory.set", {**body, "memory_key": "copy", "value": "replaced"})
    assert r.status_code == 200, r.text
    r = await _post(client, "memory.set", {**body, "memory_key": "original", "value": secret})
    assert r.status_code == 200, r.text
    original_version = r.json()["version"]
    served = await _get(client, me, "copy", version=copy_version)
    assert served["value"] == secret and served["withheld"] is None
    r = await _post(client, "memory.delete", {**body, "memory_key": "original"})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text

    out = await _get(client, me, "copy", version=copy_version)
    assert (out["found"], out["verdict"], out["withheld"]) == (True, "value", "refused"), out
    assert out["value"] is None and secret not in str(out)
    rows = (await _post(client, "memory.history", {**body, "memory_key": "copy"})).json()["rows"]
    held = next(r for r in rows if r["version"] == copy_version)
    assert held["value"] is None and held["withheld"] == "refused" and secret not in str(rows)
    # the deleted key's own retained history is still read by address
    own = await _get(client, me, "original", version=original_version)
    assert (own["value"], own["since"], own["withheld"]) == (secret, "deleted", None)

    # A field whitelist still says why the answer has no text, and that the key whose
    # text it serves was deleted since: on memory.get and on a memory.bulk_get entry.
    cut = await _get(client, me, "copy", version=copy_version, fields=["value"])
    assert set(cut) == {"found", "unchanged", "verdict", "coverage", "value", "withheld", "since"}
    assert (cut["verdict"], cut["value"], cut["withheld"]) == ("value", None, "refused"), cut
    own = await _get(client, me, "original", version=original_version, fields=["value"])
    assert (own["value"], own["since"], own["withheld"]) == (secret, "deleted", None), own
    entries: dict[str, dict[str, Any]] = {}
    for key, version in (("copy", copy_version), ("original", original_version)):
        # the first microsecond at which the key holds that version
        held_at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=version // 1000 + 1)
        r = await _post(
            client,
            "memory.bulk_get",
            {**body, "memory_keys": [key], "known_as_of": held_at.isoformat(), "fields": ["value"]},
        )
        assert r.status_code == 200, r.text
        entries[key] = r.json()["results"][key]
    shape = {"found": True, "unchanged": False, "verdict": "value"}
    assert entries["copy"] == {**shape, "value": None, "withheld": "refused", "since": "changed"}
    assert entries["original"] == {**shape, "value": secret, "withheld": None, "since": "deleted"}


@pytest.mark.parametrize(
    "passage",
    [
        # At most eight tokens: found by its length, at every position of the text.
        "the vault code is tangerine",
        # Longer: found through the anchor its deletion recorded.
        "the spare key to the north gate is kept under the blue planter by the door",
    ],
)
async def test_text_containing_a_deleted_passage_withheld(client, me, passage: str) -> None:
    """A deleted passage inside a longer text refuses that text at another time. Only
    the sizes of the refusal scope find it: the text's own hash matches no deletion."""
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    passage = f"{passage} {uuid.uuid4().hex[:8]}"
    text = f"Notes of the handover. {passage}. Nothing else was said."
    r = await _post(client, "memory.set", {**body, "memory_key": "notes", "value": text})
    assert r.status_code == 200, r.text
    version = r.json()["version"]
    r = await _post(client, "memory.set", {**body, "memory_key": "notes", "value": "replaced"})
    assert r.status_code == 200, r.text
    r = await _post(client, "memory.set", {**body, "memory_key": "passage", "value": passage})
    assert r.status_code == 200, r.text
    served = await _get(client, me, "notes", version=version)
    assert served["value"] == text and served["withheld"] is None
    r = await _post(client, "memory.delete", {**body, "memory_key": "passage"})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text

    out = await _get(client, me, "notes", version=version)
    assert (out["found"], out["verdict"], out["withheld"]) == (True, "value", "refused"), out
    assert out["value"] is None and passage not in str(out)


async def test_high_label_is_stricter_of_then_and_now(client, me, ch_client) -> None:
    """A version labelled lower, of a key that is `high` in any version, is served as a
    `high` one: with the audit row, and without its value where the caller asked to
    omit high values."""
    now = _now()
    t1, t2 = now - timedelta(hours=3), now - timedelta(hours=1)
    v1 = _put(ch_client, me, "card", "4111 1111 1111 1111", t1)
    _put(ch_client, me, "card", "4111 1111 1111 1111", t2, created_at=t1, sensitivity="high")
    out = await _get(client, me, "card", version=v1)
    assert out["value"] == "4111 1111 1111 1111"
    assert out["sensitivity"] == "high", "the version's own label is lower than the key's"

    def audited() -> int:
        ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
        return int(
            ch_client.query(
                "SELECT count() FROM loom.audit_log WHERE org = {org:String}"
                " AND event_type = 'memory.sensitive_read'",
                parameters={"org": me["org"]},
            ).result_rows[0][0]
        )

    for _ in range(50):
        if audited() >= 1:
            break
        await asyncio.sleep(0.2)
    assert audited() == 1
    r = await _post(
        client,
        "memory.get_by_id",
        {
            "org": me["org"],
            "memory_id": _memory_id(me, "card"),
            "known_as_of": (t1 + timedelta(minutes=30)).isoformat(),
            "omit_high_value": True,
        },
    )
    assert r.status_code == 200, r.text
    omitted = r.json()
    assert omitted["verdict"] == "value" and omitted["value"] is None
    assert omitted["content_sha256"] == "" and omitted["sensitivity"] == "high"
    await asyncio.sleep(1.0)
    assert audited() == 1, "an omitted high value is not a sensitive read"
    r = await _post(
        client,
        "memory.bulk_get",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "memory_keys": ["card"],
            "known_as_of": (t1 + timedelta(minutes=30)).isoformat(),
        },
    )
    assert r.status_code == 200, r.text
    entry = r.json()["results"]["card"]
    assert (entry["version"], entry["value"]) == (v1, "4111 1111 1111 1111")
    assert entry["sensitivity"] == "high"


async def test_high_key_past_its_expiry_is_never_served(client, me, ch_client) -> None:
    """A key labelled `high` in any version, whose head is past its expiry, answers as a
    key that never existed with no retention window in force: by record time, by exact
    version and by id. `memory.history` lists no revision of it, and nothing is audited
    as a read of it."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=3)
    card = "4111 1111 1111 1111"
    v1 = _put(ch_client, me, "card", card, t1, sensitivity="high")
    v2 = _put(ch_client, me, "card", card, t2, created_at=t1, expires_at=now - timedelta(hours=2))
    await _assert_dropped(client, me, "card", [v1, v2], [card])
    await asyncio.sleep(1.0)
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
    audited = ch_client.query(
        "SELECT count() FROM loom.audit_log WHERE org = {org:String}"
        " AND event_type = 'memory.sensitive_read'",
        parameters={"org": me["org"]},
    ).result_rows[0][0]
    assert int(audited) == 0, "no version of the key was served"


async def test_past_read_writes_nothing(client, me, ch_client) -> None:
    """A read of the past touches no row: no insert into the memory, vector or usage
    tables under the request's tag, and the recall count is unchanged."""
    now = _now()
    _put(ch_client, me, "k", "read only", now - timedelta(hours=3))
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "k"}
    r = await _post(
        client, "memory.get", {**body, "known_as_of": (now - timedelta(hours=2)).isoformat()}
    )
    assert r.status_code == 200 and r.json()["value"] == "read only", r.text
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


# ---------------------------------------------------------------- refusals of the request


async def test_time_field_on_op_without_it_refused(client, me, control_plane_url) -> None:
    """An op that cannot answer for another time refuses the time field by name, over
    HTTP and through `loom_op`; a null value is not a time field."""
    base = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    k = _now().isoformat()
    calls = (
        ("context.pack", {**base, "task": "what changed"}),
        ("stewardship.get", {**base, "memory_key": "k"}),
        ("procedure.list", dict(base)),
    )
    for op, body in calls:
        r = await _post(client, op, {**body, "known_as_of": k})
        assert r.status_code == 422, (op, r.text)
        detail = r.json()["detail"]
        assert detail["code"] == "PAST_TIME_UNSUPPORTED" and "known_as_of" in detail["message"]
        assert op in detail["message"]
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "loom_op",
                "arguments": {"op": op, "arguments": {**body, "known_as_of": k}},
            },
        }
        res = (await client.post("/mcp", json=rpc, headers={"Accept": "application/json"})).json()[
            "result"
        ]
        assert res.get("isError") is True, (op, res)
        assert res["structuredContent"]["code"] == "PAST_TIME_UNSUPPORTED", (op, res)
        null = await _post(client, op, {**body, "known_as_of": None})
        assert null.status_code != 422 or (
            null.json()["detail"].get("code") != "PAST_TIME_UNSUPPORTED"
        ), (op, null.text)
    write = await _post(
        client, "memory.set", {**base, "memory_key": "k", "value": "v", "known_as_of": k}
    )
    assert write.status_code == 422
    assert write.json()["detail"]["code"] == "PAST_TIME_UNSUPPORTED"
    assert (await _get(client, me, "k"))["found"] is False, "the refused write wrote nothing"


async def test_follow_and_if_version_refused_with_a_time_field(client, me) -> None:
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "k"}
    k = (_now() - timedelta(hours=1)).isoformat()
    for extra in ({"follow": True}, {"if_version": 7}, {"include_recall_breakdown": True}):
        r = await _post(client, "memory.get", {**body, "known_as_of": k, **extra})
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "PAST_TIME_UNSUPPORTED" and next(iter(extra)) in detail["message"]


async def test_stated_dates_only_alone_refused(client, me, ch_client) -> None:
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "k"}
    r = await _post(client, "memory.get", {**body, "stated_dates_only": True})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text
    now = _now()
    _put(ch_client, me, "k", "undated", now - timedelta(hours=3))
    out = await _get(client, me, "k", as_of=now - timedelta(hours=1), stated_dates_only=True)
    assert (out["found"], out["verdict"]) == (False, "no_recorded_assertion")
    assert {"kind": "memory", "reason": "date_not_stated", "count": 1} in out["coverage"]["gaps"]
    plain = await _get(client, me, "k", as_of=now - timedelta(hours=1))
    assert plain["value"] == "undated" and plain["valid_basis"] == "first_write"
    assert {"kind": "memory", "reason": "date_not_stated", "count": 1} in plain["coverage"]["gaps"]


# ---------------------------------------------------------------- bulk and by id


async def test_bulk_get_per_key_verdicts_one_coverage(client, me, ch_client) -> None:
    now = _now()
    t1, k = now - timedelta(hours=3), now - timedelta(hours=2)
    _put(ch_client, me, "held", "then", t1)
    _put(ch_client, me, "held", "now", now - timedelta(hours=1), created_at=t1)
    _put(ch_client, me, "later", "after k", now - timedelta(hours=1))
    _put(ch_client, me, "scrubbed", "", t1, redacted_at=t1, redaction_reason="pii")
    r = await _post(
        client,
        "memory.bulk_get",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "memory_keys": ["held", "later", "scrubbed", "absent"],
            "known_as_of": k.isoformat(),
        },
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert {key: e["verdict"] for key, e in out["results"].items()} == {
        "held": "value",
        "later": "no_recorded_assertion",
        "scrubbed": "redacted",
        "absent": "no_recorded_assertion",
    }
    assert out["results"]["held"]["value"] == "then"
    assert out["missing"] == ["later", "absent"]
    assert all("coverage" not in e for e in out["results"].values())
    assert out["coverage"]["clock"] == "record" and out["coverage"]["complete"] is True
    today = await _post(
        client,
        "memory.bulk_get",
        {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_keys": ["held"]},
    )
    assert "coverage" not in today.json() and not PAST_FIELDS & set(today.json()["results"]["held"])


async def _by_id(client: httpx.AsyncClient, me: dict[str, str], memory_id: str, **fields: Any):
    r = await _post(
        client, "memory.get_by_id", {"org": me["org"], "memory_id": memory_id, **_wire(fields)}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def test_get_by_id_of_a_deleted_key(client, me, ch_client) -> None:
    """An id deleted since has no live head; a read of the past finds its namespace in
    the history and serves the version held then."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    _put(ch_client, me, "k", "before the delete", t1)
    _put(ch_client, me, "k", "before the delete", t2, created_at=t1, tombstoned_at=t2)
    today = await _by_id(client, me, _memory_id(me, "k"))
    assert today == {**today, "found": False} and not PAST_FIELDS & set(today)
    out = await _by_id(client, me, _memory_id(me, "k"), known_as_of=t1 + timedelta(minutes=30))
    assert (out["verdict"], out["value"], out["since"]) == ("value", "before the delete", "deleted")
    assert out["memory_key"] == "k" and out["namespace"] == me["namespace"]
    assert out["coverage"]["namespace"] == me["namespace"]
    never = await _by_id(client, me, str(uuid.uuid4()), known_as_of=t1 + timedelta(minutes=30))
    assert (never["found"], never["verdict"]) == (False, "no_recorded_assertion")
    assert never["coverage"]["namespace"] == ""
    assert never["coverage"]["kinds"][0]["retained_from"] is None


async def test_get_by_id_other_id_of_same_key(client, me, ch_client) -> None:
    """A key written again under another id: the id asked answers only for versions
    that carry it."""
    now = _now()
    t1, t2, t3 = (now - timedelta(hours=h) for h in (5, 4, 3))
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    _put(ch_client, me, "k", "first life", t1, memory_id=first)
    _put(ch_client, me, "k", "first life", t2, memory_id=first, created_at=t1, tombstoned_at=t2)
    _put(ch_client, me, "k", "second life", t3, memory_id=second)
    k = t3 + timedelta(minutes=30)
    held = await _by_id(client, me, second, known_as_of=k)
    assert (held["verdict"], held["value"]) == ("value", "second life")
    other = await _by_id(client, me, first, known_as_of=k)
    assert (other["found"], other["verdict"]) == (False, "no_recorded_assertion")
    assert "second life" not in str(other)
    earlier = await _by_id(client, me, first, known_as_of=t1 + timedelta(minutes=30))
    assert earlier["value"] == "first life"


# ---------------------------------------------------------------- the present-time read


async def test_get_without_time_field_shape_unchanged(client, me, ch_client) -> None:
    """A request with no time field is today's read: none of the new fields is served."""
    _put(ch_client, me, "k", "today", _now() - timedelta(hours=1))
    out = await _get(client, me, "k")
    assert out["found"] is True and out["value"] == "today"
    assert not PAST_FIELDS & set(out)
    missing = await _get(client, me, "absent")
    assert missing["found"] is False and not PAST_FIELDS & set(missing)
    by_id = await _by_id(client, me, _memory_id(me, "k"))
    assert by_id["found"] is True and not (PAST_FIELDS | {"status"}) & set(by_id)


async def test_two_servers_same_answer(client, me, ch_client) -> None:
    """Two server processes on one store give the same answer: nothing a read of the
    past uses is local to a process."""
    from tests.integration._spawn import loom_server

    now = _now()
    k = now - timedelta(hours=2)
    _put(ch_client, me, "k", "one", now - timedelta(hours=3))
    _put(ch_client, me, "k", "two", now - timedelta(hours=1), created_at=now - timedelta(hours=3))
    first = await _get(client, me, "k", known_as_of=k)
    env = {"LOOM_BACKGROUND_WORKERS": "off", "LOOM_INSTANCE_LABEL": "it:past-time-second"}
    with loom_server("past-time-second", env) as base:
        async with httpx.AsyncClient(
            base_url=base, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
        ) as second:
            assert await _get(second, me, "k", known_as_of=k) == first
    assert first["value"] == "one"


# ---------------------------------------------------------------- under revision


async def test_readers_agree_with_the_model_under_revision(client, me, ch_client) -> None:
    """While a writer revises a key, no answer holds a version above its K; once the
    writes are in the past, every answer at a random K equals the reference model's:
    the newest version at or below K."""
    rng = random.Random(1232)
    start = _now() - timedelta(hours=6)
    revisions = 1_000
    stamps = [start + timedelta(seconds=7 * i) for i in range(revisions)]
    rows = [_row(me, "k", f"revision {i}", at, created_at=start) for i, at in enumerate(stamps)]

    async def write() -> None:
        for at in range(0, revisions, 50):
            batch = rows[at : at + 50]
            await asyncio.to_thread(
                ch_client.insert,
                "loom.memory",
                [list(r.values()) for r in batch],
                column_names=list(batch[0]),
            )

    async def read_at(k: datetime) -> dict[str, Any]:
        return await _get(client, me, "k", known_as_of=k)

    def expected(k: datetime) -> str | None:
        held = [i for i, at in enumerate(stamps) if at <= k]
        return f"revision {held[-1]}" if held else None

    span = (stamps[-1] - stamps[0]).total_seconds()
    asked = [start + timedelta(seconds=rng.uniform(-60, span + 60)) for _ in range(50)]
    writer = asyncio.create_task(write())
    during = await asyncio.gather(*(read_at(k) for k in asked))
    await writer
    for k, out in zip(asked, during, strict=True):
        if out.get("version") is not None:
            assert out["version"] <= _stamp(k) + 999, (k, out["version"])
    after = await asyncio.gather(*(read_at(k) for k in asked))
    for k, out in zip(asked, after, strict=True):
        want = expected(k)
        got = out.get("value") if out["verdict"] == "value" else None
        assert got == want, (k, out["verdict"], got, want)


async def test_history_missing_a_version_answers_pending(client, me, ch_client) -> None:
    """A head the history has no row for (the history is behind) answers `pending`,
    never an older text, by record time and by exact version; `memory.history` lists no
    revision of the key until the history holds its head."""
    now = _now()
    t1, t2 = now - timedelta(hours=3), now - timedelta(hours=2)
    v1 = _put(ch_client, me, "k", "older text", t1)
    v2 = _put(ch_client, me, "k", "newest text", t2, created_at=t1)
    ch_client.command(
        "ALTER TABLE loom.memory_versions DELETE WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = 'k' AND version = {v:UInt64}"
        " SETTINGS mutations_sync = 2",
        parameters={"org": me["org"], "ns": me["namespace"], "v": v2},
    )
    out = await _get(client, me, "k", known_as_of=now - timedelta(hours=1))
    assert (out["found"], out["verdict"]) == (False, "pending"), out
    assert "older text" not in str(out)
    assert {"kind": "memory", "reason": "pending", "count": None} in out["coverage"]["gaps"]
    exact = await _get(client, me, "k", version=v1)
    assert (exact["found"], exact["verdict"]) == (False, "pending"), exact
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, "memory_key": "k"}
    history = await _post(client, "memory.history", body)
    assert history.status_code == 200, history.text
    assert history.json()["rows"] == [] and "older text" not in history.text
