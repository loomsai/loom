"""A namespace's shared copies at a past record time, against the server and a
ClickHouse the run started.

A test writes a shared row with a stamp of its own choosing straight into `loom.shared`
(the view copies it into the history of shared copies), so the instants asked lie
outside the settle window; it promotes through the wire when the stored vector or the
write path matters.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity, past_rate_limit
from tests.integration.test_past_time_get import (
    AGENT,
    _ledger_row,
    _ledger_version,
    _now,
    _post,
    _put,
    _stamp,
    _wire,
    admin,  # noqa: F401 — the fixture of an org admin's client, used by name
)
from tests.integration.test_past_time_search import _just_after, _keys, _search

pytestmark = pytest.mark.usefixtures("ch_target_required")

SHARED_AGENT = "_shared"
NO_SHARED_COPY = "this op reads no shared copy"
REDACTED = '"[REDACTED]"'
_SCOPE = "org = {org:String} AND namespace = {ns:String}"


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-shared")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _h(hours: float) -> timedelta:
    return timedelta(hours=hours)


def _params(me: dict[str, str]) -> dict[str, str]:
    return {"org": me["org"], "ns": me["namespace"]}


def _source(me: dict[str, str], key: str, user: str = "-") -> str:
    """The source a promotion records: the private row the copy was made from."""
    return f"{me['org']}/{me['namespace']}/{AGENT}/{user}/-/{key}"


def _share(
    ch: Any,
    me: dict[str, str],
    key: str,
    text: str,
    at: datetime,
    *,
    retired: bool = False,
    user: str = "-",
) -> int:
    """Write one row of the shared copy `key` stamped `at`, as a promote does, or with
    `retired` as a demote does. The insert carries no setting of its own: it is the
    insert of a build that does not know the history. Returns the version."""
    row = {
        "org": me["org"],
        "namespace": me["namespace"],
        "memory_key": key,
        "value": json.dumps(text),
        "memory_type": "semantic",
        "confidence": 1.0,
        "promoted_from": [_source(me, key, user)],
        "promotion_event": str(uuid.uuid4()),
        "promoted_by": "explicit",
        "promoted_at": at,
        "reversible_until": at + timedelta(days=7),
        "tombstoned_at": at if retired else None,
        "version": _stamp(at),
    }
    ch.insert("loom.shared", [list(row.values())], column_names=list(row))
    return int(row["version"])


def _history(ch: Any, me: dict[str, str], key: str | None = None) -> list[tuple[Any, ...]]:
    """The rows of the history of shared copies: key, version, value, retired."""
    where = _SCOPE + (" AND memory_key = {key:String}" if key else "")
    return list(
        ch.query(
            "SELECT memory_key, version, value, isNotNull(tombstoned_at) FROM loom.shared_versions"
            f" FINAL WHERE {where} ORDER BY memory_key, version",
            parameters={**_params(me), "key": key or ""},
        ).result_rows
    )


def _drop_history(ch: Any, me: dict[str, str], key: str, version: int) -> None:
    """Remove one row from the history, leaving `loom.shared` as it is: the state of a
    copy written before the history began, or of one whose row has not arrived."""
    ch.command(
        f"ALTER TABLE loom.shared_versions DELETE WHERE {_SCOPE} AND memory_key = {{key:String}}"
        " AND version = {v:UInt64} SETTINGS mutations_sync = 2",
        parameters={**_params(me), "key": key, "v": version},
    )


async def _shared(
    client: httpx.AsyncClient, me: dict[str, str], query: str, **fields: Any
) -> dict[str, Any]:
    return await _search(client, me, query, scope="shared", **fields)


def _shared_hits(out: dict[str, Any]) -> list[dict[str, Any]]:
    return [h for h in out["results"] if h["agent"] == SHARED_AGENT]


def _kind(out: dict[str, Any], kind: str = "shared") -> dict[str, Any]:
    return next(k for k in out["coverage"]["kinds"] if k["kind"] == kind)


def _gaps(out: dict[str, Any]) -> list[tuple[str, Any]]:
    return [(g["reason"], g.get("count")) for g in out["coverage"]["gaps"] if g["kind"] == "shared"]


async def _wire_promote(
    admin: httpx.AsyncClient,  # noqa: F811 — the imported fixture
    me: dict[str, str],
    key: str,
    text: str,
    **identity: str,
) -> int:
    """Set `key` and promote it through the wire. Returns the version of the copy."""
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, **identity}
    r = await _post(admin, "memory.set", {**body, "memory_key": key, "value": text})
    assert r.status_code == 200, r.text
    r = await _post(admin, "memory.promote", {**body, "memory_key": key})
    assert r.status_code == 200, r.text
    return int(r.json().get("version") or 0)


# ---------------------------------------------------------------- the write path


async def test_promote_writes_one_history_row(admin, me, ch_client) -> None:  # noqa: F811
    """A promote leaves one row in the history, equal in every column to the row of
    `loom.shared`, and the same block sent twice leaves one. Fails when the view is
    dropped (no row) or when the history is not keyed by (key, version) (two rows)."""
    await _wire_promote(admin, me, "office", "the Osaka office opens at nine")
    columns = (
        "org, namespace, memory_key, value, memory_type, confidence, promoted_from,"
        " promotion_event, promoted_from_candidate_id, promoted_by, rationale, promoted_at,"
        " reversible_until, superseded_by, tombstoned_at, version"
    )

    def rows(table: str) -> list[tuple[Any, ...]]:
        return list(
            ch_client.query(
                f"SELECT {columns} FROM {table} FINAL WHERE {_SCOPE}", parameters=_params(me)
            ).result_rows
        )

    head = rows("loom.shared")
    assert len(head) == 1 and rows("loom.shared_versions") == head
    ch_client.insert("loom.shared", [list(head[0])], column_names=columns.split(", "))
    ch_client.insert("loom.shared", [list(head[0])], column_names=columns.split(", "))
    assert rows("loom.shared_versions") == head


async def test_insert_of_a_build_without_the_setting_fills_the_history_once(
    client, me, ch_client
) -> None:
    """A row inserted with none of this build's insert settings, as a build before the
    history writes it, is in the history once and is served at a past time."""
    now = _now()
    version = _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    assert _history(ch_client, me) == [
        ("office", version, '"the Osaka office opens at nine"', False)
    ]
    out = await _shared(client, me, "Osaka office", known_as_of=now - _h(2))
    assert _keys(out) == ["office"]


async def test_concurrent_promotes_and_demotes_fill_the_mirror(
    admin,  # noqa: F811
    client,
    me,
    ch_client,
) -> None:
    """300 promotes and demotes of 20 keys, five at a time: the history holds every
    row `loom.shared` was sent, once on disk after a merge, its newest row of each key
    is the current one, and a search at the instant after each write returns the copy
    of then: the version a promote wrote, and no copy after a demote. Fails when the
    history is sorted by more than (key, version), which keeps a row sent twice, or
    when a read takes a later version for the one at the time asked."""
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    keys = [f"k{n}" for n in range(20)]
    for key in keys:
        r = await past_rate_limit(
            lambda key=key: _post(
                admin, "memory.set", {**scope, "memory_key": key, "value": f"the note {key}"}
            )
        )
        assert r.status_code == 200, r.text
    gate = asyncio.Semaphore(5)
    done: list[tuple[str, str, int]] = []

    async def one(n: int) -> None:
        op = "memory.demote" if n % 3 == 2 else "memory.promote"
        key = keys[n % len(keys)]
        async with gate:
            r = await past_rate_limit(lambda: _post(admin, op, {**scope, "memory_key": key}))
        done.append((op, key, r.status_code))

    await asyncio.gather(*(one(n) for n in range(300)))
    # A promote or a demote that lost a race for its key is refused, never half written.
    assert {status for _, _, status in done} <= {200, 409, 503}, done
    assert sum(status == 200 for _, _, status in done) >= 100
    sent = ch_client.query(
        f"SELECT memory_key, version, isNotNull(tombstoned_at) FROM loom.shared WHERE {_SCOPE}"
        " GROUP BY memory_key, version, tombstoned_at ORDER BY memory_key, version",
        parameters=_params(me),
    ).result_rows
    held = [(key, version, retired) for key, version, _, retired in _history(ch_client, me)]
    assert held and set(sent) <= set(held)
    # Merged, the table holds one row a version with no FINAL: rows equal in
    # (key, version) collapse, and no other column is in the sort key.
    ch_client.command("OPTIMIZE TABLE loom.shared_versions FINAL")
    on_disk = ch_client.query(
        f"SELECT count() FROM loom.shared_versions WHERE {_SCOPE}", parameters=_params(me)
    ).result_rows[0][0]
    assert on_disk == len(held) == len({(key, version) for key, version, _ in held})

    async def at(key: str, version: int, retired: bool) -> None:
        """The copy of `key` a search at the instant after `version` returns."""
        async with gate:
            r = await past_rate_limit(
                lambda: client.post(
                    "/v1/memory.search",
                    json={
                        **scope,
                        "query": f"the note {key}",
                        "scope": "shared",
                        "top_k": len(keys),
                        **_wire({"known_as_of": _just_after(version)}),
                    },
                )
            )
        assert r.status_code == 200, r.text
        found = [int(h["version"]) for h in r.json()["results"] if h["memory_key"] == key]
        assert found == ([] if retired else [version]), (key, version, retired)

    await asyncio.gather(*(at(*row) for row in held))
    current = ch_client.query(
        f"SELECT memory_key, version FROM loom.shared FINAL WHERE {_SCOPE} ORDER BY memory_key",
        parameters=_params(me),
    ).result_rows
    newest: dict[str, int] = {}
    for key, version, _ in held:
        newest[key] = max(newest.get(key, 0), version)
    assert dict(current) == newest


# ---------------------------------------------------------------- what is served


async def test_copy_of_then_is_served_with_what_happened_since(client, me, ch_client) -> None:
    """A copy promoted again after K is served as it was at K, marked `changed` with
    when it was replaced; the words of the later text find nothing at K. Fails when the
    read takes the text from `loom.shared`: it then returns the later text."""
    now = _now()
    first = _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    second = _share(ch_client, me, "office", "the Lisbon branch closes at five", now - _h(1))
    out = await _shared(client, me, "Osaka office nine", known_as_of=now - _h(2))
    (hit,) = out["results"]
    assert (hit["memory_key"], hit["agent"], hit["user_id"], hit["session_id"]) == (
        "office",
        SHARED_AGENT,
        "-",
        "-",
    )
    assert "Osaka office opens at nine" in hit["content_excerpt"]
    assert (hit["since"], hit["matched_on"], hit["withheld"]) == ("changed", "words", None)
    assert int(hit["version"]) == first and hit["actor"] == "explicit"
    assert datetime.fromisoformat(hit["superseded_at"]) == datetime.fromisoformat(
        (now - _h(1)).isoformat()
    )
    assert second > first
    shared = _kind(out)
    assert shared["level"] == "exact"
    assert datetime.fromisoformat(shared["retained_from"]) == now - _h(3)
    assert _gaps(out) == [] and out["coverage"]["complete"] is True
    later = await _shared(client, me, "Lisbon branch five", known_as_of=now - _h(2))
    assert later["results"] == []
    current = await _shared(client, me, "Lisbon branch five", known_as_of=now - _h(0.5))
    assert [(h["memory_key"], h["since"]) for h in current["results"]] == [("office", "current")]
    assert current["results"][0].get("superseded_at") is None


async def test_copy_demoted_since_is_served_and_marked(client, me, ch_client) -> None:
    """A copy demoted after K is served at K marked `deleted`; at a K after the demote
    the namespace shares nothing. Fails when a demote's row is read as a copy."""
    now = _now()
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(1), retired=True)
    out = await _shared(client, me, "Osaka office", known_as_of=now - _h(2))
    assert [(h["memory_key"], h["since"]) for h in out["results"]] == [("office", "deleted")]
    assert "Osaka office" in out["results"][0]["content_excerpt"]
    after = await _shared(client, me, "Osaka office", known_as_of=now - _h(0.5))
    assert after["results"] == [] and _gaps(after) == []


async def test_private_scope_adds_the_shared_copies_of_then(admin, client, me, ch_client) -> None:  # noqa: F811
    """A search of the caller's own rows at K also returns the namespace's shared copies
    of K, as a search with no time field adds today's; a copy unchanged since is found
    by its stored vector and one changed since by its words alone."""
    await _wire_promote(admin, me, "office", "the Osaka office opens at nine")
    await _wire_promote(admin, me, "depot", "the Kyoto depot ships on Mondays")
    first = {key: version for key, version, _, _ in _history(ch_client, me)}
    await _wire_promote(admin, me, "office", "the Lisbon branch closes at five")
    k = _just_after(max(first.values()))
    out = await _search(client, me, "Osaka office opens at nine", known_as_of=k)
    by_agent = {(h["agent"], h["memory_key"]): h for h in out["results"]}
    # The private row of `office` was rewritten after K: it is the text of K too.
    assert (AGENT, "office") in by_agent and (SHARED_AGENT, "office") in by_agent
    copy = by_agent[(SHARED_AGENT, "office")]
    assert (copy["since"], copy["matched_on"]) == ("changed", "words")
    assert "Osaka office" in copy["content_excerpt"] and int(copy["version"]) == first["office"]
    assert {k["kind"]: k["level"] for k in out["coverage"]["kinds"]}["shared"] == "exact"
    depot = await _shared(client, me, "Kyoto depot ships on Mondays", known_as_of=k)
    (hit,) = [h for h in depot["results"] if h["memory_key"] == "depot"]
    assert (hit["since"], hit["matched_on"]) == ("current", "vector")
    assert hit["similarity"] > 0.5
    # A filter a shared copy cannot satisfy returns none: a copy lies under no user.
    narrowed = await _search(
        client, me, "Osaka office opens at nine", known_as_of=k, tags=["nothing-carries-this"]
    )
    assert _shared_hits(narrowed) == []


async def test_reads_by_key_name_shared_at_none(client, me, ch_client) -> None:
    """memory.get and memory.list at a past time read no shared copy and say so."""
    now = _now()
    _put(ch_client, me, "k", "the Osaka office opens at nine", now - _h(3))
    _share(ch_client, me, "k", "the Osaka office opens at nine", now - _h(3))
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    at = _wire({"known_as_of": now - _h(2)})
    for op, body in (("memory.get", {"memory_key": "k"}), ("memory.list", {})):
        r = await _post(client, op, {**scope, **body, **at})
        assert r.status_code == 200, r.text
        shared = _kind(r.json())
        assert (shared["level"], shared["reason"]) == ("none", NO_SHARED_COPY), op
        assert SHARED_AGENT not in r.text, op


# ---------------------------------------------------------------- what the history lacks


async def test_time_before_the_history_names_the_gap(client, me, ch_client) -> None:
    """At a K before the first row the history holds no copy is served and the kind's
    gap says why. Fails when the check on the history's first row is removed: the
    answer is then empty and complete."""
    now = _now()
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(1))
    out = await _shared(client, me, "Osaka office", known_as_of=now - _h(2))
    assert out["results"] == []
    assert _gaps(out) == [("before_retained_history", None)]
    assert out["coverage"]["complete"] is False
    assert datetime.fromisoformat(_kind(out)["retained_from"]) == now - _h(1)


async def test_copy_older_than_the_history_is_counted_not_served(client, me, ch_client) -> None:
    """A live copy the history holds no row of is counted in the gap and not served:
    its text at K cannot be proved. Fails when the read falls back to `loom.shared`."""
    now = _now()
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    old = _share(ch_client, me, "depot", "the Osaka depot ships on Mondays", now - _h(3))
    _drop_history(ch_client, me, "depot", old)
    out = await _shared(client, me, "Osaka", known_as_of=now - _h(2))
    assert _keys(out) == ["office"]
    assert _gaps(out) == [("before_retained_history", 1)]
    assert out["coverage"]["complete"] is False
    assert "1 predates retained history" in out["coverage"]["summary"]


async def test_empty_history_beside_a_live_copy_names_the_gap(client, me, ch_client) -> None:
    """A namespace that shares a copy and has no history of one answers with the gap."""
    now = _now()
    old = _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    _drop_history(ch_client, me, "office", old)
    out = await _shared(client, me, "Osaka office", known_as_of=now - _h(2))
    assert out["results"] == [] and _gaps(out) == [("before_retained_history", None)]


@pytest.mark.parametrize("removal", ["retired", "deleted"])
async def test_copy_removed_in_place_serves_nothing(client, me, ch_client, removal: str) -> None:
    """A copy whose current row was retired in place, or deleted, is served at no K and
    counted in no gap: the removal left the history behind it. Fails when the current
    row is not compared with the history's newest."""
    now = _now()
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    _share(ch_client, me, "depot", "the Osaka depot ships on Mondays", now - _h(3))
    statement = "UPDATE tombstoned_at = now() WHERE" if removal == "retired" else "DELETE WHERE"
    ch_client.command(
        f"ALTER TABLE loom.shared {statement} {_SCOPE} AND memory_key = 'office'"
        " SETTINGS mutations_sync = 2",
        parameters=_params(me),
    )
    out = await _shared(client, me, "Osaka", known_as_of=now - _h(2))
    assert _keys(out) == ["depot"] and _gaps(out) == []


async def test_current_row_above_the_history_is_pending(client, me, ch_client) -> None:
    """A key whose current row the history does not hold yet is counted as `pending`
    and not served."""
    now = _now()
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    newer = _share(ch_client, me, "office", "the Osaka office opens at ten", now - _h(1))
    _drop_history(ch_client, me, "office", newer)
    out = await _shared(client, me, "Osaka office", known_as_of=now - _h(2))
    assert out["results"] == [] and _gaps(out) == [("pending", 1)]
    assert "1 is still arriving" in out["coverage"]["summary"]


# ---------------------------------------------------------------- erasure, redaction, refusal


async def test_user_erasure_removes_the_history_of_the_users_copies(
    admin,  # noqa: F811
    client,
    me,
    ch_client,
) -> None:
    """A user's erasure deletes the history rows of every copy promoted from the user's
    rows, and a search of a time before it finds none in either scope; a copy of
    another source stays. Fails when the step `shared_versions.delete` is removed."""
    now = _now()
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _share(ch_client, me, "theirs", "the Osaka office note of alice", now - _h(3), user=user)
    _share(
        ch_client, me, "theirs", "the Osaka office note of alice, again", now - _h(2.5), user=user
    )
    _share(ch_client, me, "other", "the Osaka office note of the team", now - _h(3))
    k = now - _h(2)
    assert sorted(_keys(await _shared(client, me, "Osaka office note", known_as_of=k))) == [
        "other",
        "theirs",
    ]
    r = await _post(
        admin,
        "erasure.request",
        {"org": me["org"], "scope_type": "user_id", "scope_value": user, "requester": "o@l.test"},
    )
    assert r.status_code == 200, r.text
    assert [key for key, *_ in _history(ch_client, me)] == ["other"]
    for scope in ("shared", "private"):
        out = await _search(client, me, "Osaka office note of alice", scope=scope, known_as_of=k)
        # An erasure that finished within the ledger's clock margin still hides every
        # shared copy of the namespace, so the other copy may be absent too.
        assert "theirs" not in [h["memory_key"] for h in _shared_hits(out)], scope
        assert "alice" not in str(out["results"]), scope


async def test_namespace_erasure_removes_the_history(admin, client, me, ch_client) -> None:  # noqa: F811
    """A namespace's erasure leaves no row of it in the history, and a search of a time
    before it is that of a namespace that shares nothing."""
    now = _now()
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    k = now - _h(2)
    assert _keys(await _shared(client, me, "Osaka office", known_as_of=k)) == ["office"]
    r = await _post(
        admin,
        "erasure.request",
        {
            "org": me["org"],
            "scope_type": "namespace",
            "scope_value": me["namespace"],
            "requester": "ops@loom.test",
        },
    )
    assert r.status_code == 200, r.text
    assert _history(ch_client, me) == []
    for scope in ("shared", "private"):
        out = await _search(client, me, "Osaka office", scope=scope, known_as_of=k)
        assert out["results"] == [] and _gaps(out) == [], scope


@pytest.fixture
async def saga_ch() -> AsyncIterator[Any]:
    """The server's own client in this process, for a saga step the test runs itself."""
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


def _user_steps(*names: str) -> list[tuple[str, Any]]:
    """The steps `names` of a user's erasure, in the saga's order."""
    from server.erasure.app.saga_steps import USER_STEPS

    order = [name for name, _ in USER_STEPS]
    # The history is deleted directly after the copies are retired.
    assert order.index("shared_versions.delete") == order.index("shared.tombstone") + 1
    return [step for step in USER_STEPS if step[0] in names]


async def _run_steps(steps: list[tuple[str, Any]], org: str, user: str, ch: Any) -> None:
    from server.erasure.store import mutations as erasure_mutations

    for name, step in steps:
        with erasure_mutations.step_scope(name):
            await step(org, user, ch=ch)


@pytest.mark.parametrize("scope_type", ["user_id", "namespace_list"])
async def test_erasure_by_older_build_found_by_reverify(
    client, me, ch_client, saga_ch, capsys: pytest.CaptureFixture[str], scope_type: str
) -> None:
    """An erasure of a user, or of a namespace, that a build with no step for the
    history completed leaves the history rows of the copies it retired.
    `loom erasure-re-verify --completed-since` counts them, and with `--resume` runs
    `shared_versions.delete` over the versions stamped before the erasure's census; a
    copy promoted in the scope after it stays. Fails when the command does not count
    the table: it then answers that nothing is left while the text is still on disk."""
    from server.cli import hygiene
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app.saga import checkpoint, request_row_template
    from server.erasure.app.saga_steps import NAMESPACE_STEPS, USER_STEPS
    from server.erasure.store import steps_memory
    from tests.integration.test_erasure_re_verify_completed_ch import _args

    now = _now()
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _share(ch_client, me, "theirs", "the Osaka office note of alice", now - _h(3), user=user)
    _share(
        ch_client, me, "theirs", "the Osaka office note of alice, again", now - _h(2.5), user=user
    )
    _share(ch_client, me, "other", "the Osaka office note of the team", now - _h(3))
    # The older build's saga: the steps it knows, and a clean census, an hour ago.
    if scope_type == "user_id":
        await _run_steps(_user_steps("shared.tombstone"), me["org"], user, saga_ch)
        steps, scope_value, left = USER_STEPS, user, 2
    else:
        await steps_memory.delete_shared_by_namespace(me["org"], [me["namespace"]], ch=saga_ch)
        scope = {"namespaces": [me["namespace"]], "purge": False, "external": False}
        steps, scope_value, left = NAMESPACE_STEPS, json.dumps(scope), 3
    recorded = (now - _h(1)).replace(tzinfo=None, microsecond=0)
    verified = recorded + timedelta(minutes=1)
    erasure_id = str(uuid.uuid4())
    known = [name for name, _ in steps if name != "shared_versions.delete"]
    assert len(known) == len(steps) - 1
    await checkpoint(
        row=request_row_template(
            erasure_id=erasure_id,
            input=ErasureRequestInput(
                org=me["org"],
                scope_type=scope_type,
                scope_value=scope_value,
                requester="itest",
                **({} if scope_type == "user_id" else {"external": False}),
            ),
            actor="itest",
            requested_at=recorded,
            attempts=1,
            reference="",
            detail="",
        ),
        status="completed",
        steps_completed=[*known, "verify.residue"],
        current_step=len(known) + 1,
        completed_at=verified,
        extra={"residue_count": 0, "residue": "{}", "verified_at": verified},
    )
    # A copy promoted in the scope after the erasure: later activity, which the command keeps.
    later = _share(
        ch_client, me, "theirs-later", "a note alice wrote since", now - _h(0.5), user=user
    )
    assert [key for key, *_ in _history(ch_client, me)] == [
        "other",
        "theirs",
        "theirs",
        "theirs-later",
    ]
    # The copy the erasure retired in place is served at no time, its history kept or not.
    k = now - _h(2)
    for scope_asked in ("shared", "private"):
        out = await _search(
            client, me, "Osaka office note of alice", scope=scope_asked, known_as_of=k
        )
        assert "theirs" not in [h["memory_key"] for h in _shared_hits(out)], scope_asked

    args = _args(me["org"], erasure_id, recorded - timedelta(minutes=1))
    # Read-only: the rows are counted, and none is deleted.
    assert await hygiene._re_verify_run(saga_ch, args) == 1
    assert f"    shared_versions before the census: {left}\n" in capsys.readouterr().out
    assert len(_history(ch_client, me)) == 4

    args.resume = True
    assert await hygiene._re_verify_run(saga_ch, args) == 0
    said = f"    shared_versions before the census: deleted {left}; left 0\n"
    assert said in capsys.readouterr().out
    kept = [("other", _stamp(now - _h(3)))] if scope_type == "user_id" else []
    assert [(key, version) for key, version, *_ in _history(ch_client, me)] == [
        *kept,
        ("theirs-later", later),
    ]

    args.resume = False
    assert await hygiene._re_verify_run(saga_ch, args) == 0
    assert "    shared_versions before the census: 0\n" in capsys.readouterr().out


async def test_erasure_killed_between_the_two_shared_steps(client, me, ch_client, saga_ch) -> None:
    """A user's erasure stopped after `shared.tombstone` and before
    `shared_versions.delete` holds the history rows of the user's copies. Until it is
    resumed a search of a time before it returns no hit, no marker and no count for a
    shared copy, in either scope; once the remaining step has run the history holds no
    row of the user's copies. Fails when the unfinished erasure does not hide the
    copies, or when the resumed step leaves a row."""
    now = _now()
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _share(ch_client, me, "theirs", "the Osaka office note of alice", now - _h(3), user=user)
    _share(ch_client, me, "other", "the Osaka office note of the team", now - _h(3))
    k = now - _h(2)
    erasure_id = _ledger_row(ch_client, me, "user_id", user, "in_progress")
    try:
        await _run_steps(_user_steps("shared.tombstone"), me["org"], user, saga_ch)
        assert [key for key, *_ in _history(ch_client, me)] == ["other", "theirs"]
        for scope in ("shared", "private"):
            out = await _search(client, me, "Osaka office note", scope=scope, known_as_of=k)
            assert _shared_hits(out) == [] and _gaps(out) == [], scope
            assert _kind(out).get("retained_from") is None, scope
            assert "alice" not in str(out["results"]), scope
        # The recovery worker resumes the saga at the step after its last checkpoint.
        await _run_steps(_user_steps("shared_versions.delete"), me["org"], user, saga_ch)
    finally:
        _ledger_version(ch_client, me, erasure_id, "user_id", user, "completed", 2)
    assert [key for key, *_ in _history(ch_client, me)] == ["other"]
    for scope in ("shared", "private"):
        out = await _search(client, me, "Osaka office note", scope=scope, known_as_of=k)
        assert [h["memory_key"] for h in _shared_hits(out)] == ["other"], scope


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
async def test_unfinished_erasure_hides_every_shared_copy(
    client, me, ch_client, scope_type: str
) -> None:
    """While an erasure that may reach the namespace is unfinished no shared copy is
    served, whoever it was promoted from, and the answer is that of a namespace that
    shares nothing. Fails when the ledger is not read after the content statement."""
    now = _now()
    _share(ch_client, me, "office", "the Osaka office opens at nine", now - _h(3))
    k = now - _h(2)
    assert _keys(await _shared(client, me, "Osaka office", known_as_of=k)) == ["office"]
    value = "someone" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        for scope in ("shared", "private"):
            out = await _search(client, me, "Osaka office", scope=scope, known_as_of=k)
            assert out["results"] == [] and _gaps(out) == [], scope
            assert _kind(out).get("retained_from") is None, scope
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)


async def test_redaction_scrubs_the_history_and_the_copy_is_never_a_hit(
    admin,  # noqa: F811
    client,
    me,
    ch_client,
) -> None:
    """Redacting a version that was promoted scrubs its copy in the history, also once
    `loom.shared` holds a later promotion of the key, and the scrubbed copy is a hit at
    no K. Fails when the redaction scrubs `loom.shared` alone."""
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    r = await _post(admin, "memory.set", {**scope, "memory_key": "vault", "value": secret})
    assert r.status_code == 200, r.text
    first = r.json()
    r = await _post(admin, "memory.promote", {**scope, "memory_key": "vault"})
    assert r.status_code == 200, r.text
    await _wire_promote(admin, me, "vault", "the vault code was rotated")
    ((_, copy_version, held, _), (_, _, later, _)) = _history(ch_client, me, "vault")
    assert json.loads(held) == secret and json.loads(later) == "the vault code was rotated"
    k = _just_after(copy_version)
    assert _keys(await _shared(client, me, "vault code tangerine", known_as_of=k)) == ["vault"]
    r = await _post(
        admin,
        "memory.redact",
        {"org": me["org"], "memory_id": first["memory_id"], "version": str(first["version"])},
    )
    assert r.status_code == 200 and r.json()["redacted"] is True, r.text
    assert [value for _, _, value, _ in _history(ch_client, me, "vault")] == [REDACTED, later]
    out = await _shared(client, me, "vault code tangerine", known_as_of=k)
    assert out["results"] == [] and secret not in str(out)
    again = await _shared(client, me, "REDACTED", known_as_of=k)
    assert again["results"] == []


async def test_refused_text_of_a_shared_copy_is_withheld(client, me, ch_client) -> None:
    """A shared copy whose text its writer deleted since is a hit with no text."""
    now = _now()
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    _share(ch_client, me, "vault", secret, now - _h(3))
    _share(ch_client, me, "vault", "the vault code was rotated", now - _h(1))
    k = now - _h(2)
    served = await _shared(client, me, "vault code tangerine", known_as_of=k)
    assert _keys(served) == ["vault"] and secret in served["results"][0]["content_excerpt"]
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    r = await _post(client, "memory.set", {**body, "memory_key": "original", "value": secret})
    assert r.status_code == 200, r.text
    r = await _post(client, "memory.delete", {**body, "memory_key": "original"})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text
    out = await _shared(client, me, "vault code tangerine", known_as_of=k)
    (hit,) = out["results"]
    assert (hit["memory_key"], hit["withheld"], hit["content_excerpt"]) == ("vault", "refused", "")
    assert secret not in str(out)
