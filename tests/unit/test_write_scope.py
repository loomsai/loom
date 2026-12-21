"""Writes resolve the row they act on under the request's read scope.

A token pinned to user U that names `agent="*"` (or addresses a row by id)
must not delete, lock, touch, outcome or hash-probe user V's row: V's row is
simply not found. The store is faked here; it honours the scope it is given
the way `get_by_key` / `get_by_id` do, so each test shows the handler passed
the request's scope and not the whole namespace.
"""

from __future__ import annotations

import asyncio
import contextvars
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.identity.domain.read_scope import (
    bind_request_read_filters,
    resolve_read_filters,
    row_in_read_scope,
)
from server.memory.domain.fact_scope import EVERYWHERE_KEY

_V_ROW = SimpleNamespace(
    memory_id="00000000-0000-0000-0000-00000000000v",
    memory_key="k",
    namespace="n",
    evidence_count=1,
    agent="bot",
    user_id="V",
    session_id="-",
    value="V's secret",
    pinned=False,
    lock_mode="",
    lock_until=None,
    status="active",
    sensitivity="",
)


def _pinned(user: str = "U") -> AuthInfo:
    return AuthInfo(
        subject="sa:bot",
        org="o",
        namespaces=("n",),
        roles=("writer",),
        is_service_account=True,
        read_user_id=user,
    )


def _run_as(auth: AuthInfo | None, coro_fn: Any) -> Any:
    """Run `coro_fn()` with `auth` bound the way the transport binds it, in a
    fresh context so nothing leaks into other tests."""

    def go() -> Any:
        set_current_auth(auth)
        if auth is not None:
            bind_request_read_filters(
                auth,
                resolve_read_filters(requested=None, user_id=None, session_id=None, auth=auth),
            )
        return asyncio.run(coro_fn())

    return contextvars.Context().run(go)


@pytest.fixture
def store(monkeypatch):
    """A store holding only V's row, answering under the scope it is passed."""
    import server.memory.store as memory_repo

    calls: dict[str, list[Any]] = {"writes": [], "usage": []}

    async def get_by_key(identity, memory_key, *, scope, **kw):
        ok = memory_key == _V_ROW.memory_key and row_in_read_scope(
            scope, _V_ROW.user_id, _V_ROW.session_id
        )
        return _V_ROW if ok else None

    async def get_by_id(memory_id, *, scope, namespace=None, **kw):
        ok = memory_id == _V_ROW.memory_id and row_in_read_scope(
            scope, _V_ROW.user_id, _V_ROW.session_id
        )
        return _V_ROW if ok and namespace in (None, _V_ROW.namespace) else None

    async def get_many_by_keys(identity, keys, *, scope, **kw):
        row = await get_by_key(identity, _V_ROW.memory_key, scope=scope)
        return [row] if row is not None and row.memory_key in keys else []

    async def record_usage_event(**kw):
        calls["usage"].append(kw)

    async def insert_versions(rows, *_, **kw):
        calls["writes"].extend(rows)

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(memory_repo, "get_many_by_keys", get_many_by_keys)
    monkeypatch.setattr(memory_repo, "record_usage_event", record_usage_event)
    monkeypatch.setattr("server.memory.app.handlers.insert_memory_versions", insert_versions)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert_versions)
    return calls


def test_request_scope_is_the_whole_namespace_without_auth() -> None:
    from server.identity.app.request_scope import request_scope

    assert contextvars.Context().run(request_scope).narrowed is False


def test_request_scope_binds_the_pinned_user() -> None:
    from server.identity.app.request_scope import request_scope

    async def read():
        return request_scope()

    scope = _run_as(_pinned("U"), read)
    assert (scope.scope, scope.user_id) == ("own_user", "U")


def test_delete_with_wildcard_agent_does_not_find_another_users_row(store) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    inp = MemoryDeleteInput(org="o", namespace="n", agent="*", user_id="U", memory_key="k")
    out = _run_as(_pinned("U"), lambda: handle_memory_delete(inp))
    assert out.found is False and out.tombstoned is False
    assert store["writes"] == []


def test_lock_with_wildcard_agent_does_not_find_another_users_row(store) -> None:
    from server.memory.api.models_lock import MemoryLockInput
    from server.memory.app.lock import handle_memory_lock

    inp = MemoryLockInput(
        org="o", namespace="n", agent="*", user_id="U", memory_key="k", mode="read_only", reason="r"
    )
    out = _run_as(_pinned("U"), lambda: handle_memory_lock(inp))
    assert out.locked is False and out.reason == "not_found"
    assert store["writes"] == []


def test_touch_with_wildcard_agent_does_not_find_another_users_row(store) -> None:
    from server.memory.api.models_crud import MemoryTouchInput
    from server.memory.app.handlers import handle_memory_touch

    inp = MemoryTouchInput(
        org="o", namespace="n", agent="*", user_id="U", memory_key="k", ttl_seconds=60
    )
    _run_as(_pinned("U"), lambda: handle_memory_touch(inp))
    assert store["writes"] == []


def test_if_match_probe_does_not_disclose_another_users_hash(store) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import _set_check_if_match

    inp = MemorySetInput(
        org="o",
        namespace="n",
        agent="*",
        user_id="U",
        memory_key="k",
        value="x",
        if_match_sha256="0" * 64,
    )
    w = SimpleNamespace(input=inp, existing=None)
    with pytest.raises(HTTPException) as exc:
        _run_as(_pinned("U"), lambda: _set_check_if_match(w))
    assert exc.value.status_code == 409
    assert exc.value.detail["current_sha256"] == ""


def test_absence_precondition_refuses_a_live_row_without_probing_another_user(
    store, monkeypatch
) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import conflicts, write
    from tests.unit.test_memory_key_write_lock import FakeKeeper, _locks

    _locks(FakeKeeper(), monkeypatch)
    monkeypatch.setattr(conflicts, "start_write_config", lambda *args: None)

    async def checked(input):
        _, head = await write._set_fetch_existing(input)
        await write._set_check_if_match(SimpleNamespace(input=input, existing=head))

    monkeypatch.setattr(write, "_memory_set_phases", checked)
    present = MemorySetInput(
        org="o",
        namespace="n",
        agent="bot",
        user_id="V",
        memory_key="k",
        value="new",
        if_match_sha256="absent",
    )
    with pytest.raises(HTTPException) as exc:
        _run_as(None, lambda: write._handle_memory_set(present))
    assert exc.value.status_code == 409 and exc.value.detail["code"] == "PRECONDITION_FAILED"
    own = present.model_copy(update={"user_id": "U"})
    _run_as(_pinned("U"), lambda: write._handle_memory_set(own))
    assert store["writes"] == []


@pytest.mark.parametrize("by", ["id", "key"])
def test_outcome_on_another_users_row_is_not_recorded(store, monkeypatch, by) -> None:
    import server.core.ch as ch_mod
    from server.memory.api.models_temporal import MemoryOutcomeInput
    from server.memory.app.ops import handle_memory_outcome

    class _NoCH:
        def __getattr__(self, name):
            raise AssertionError("no counter may be read or written for a foreign row")

    monkeypatch.setattr(ch_mod, "get_client", lambda: _NoCH())
    target = {"memory_id": _V_ROW.memory_id} if by == "id" else {"memory_key": "k"}
    inp = MemoryOutcomeInput(org="o", namespace="n", outcome="negative", weight=100, **target)
    out = _run_as(_pinned("U"), lambda: handle_memory_outcome(inp))
    assert out.recorded is False and out.quarantined is False
    assert store["usage"] == []


def test_outcome_by_id_in_another_namespace_is_not_recorded(store, monkeypatch) -> None:
    import server.core.ch as ch_mod
    from server.memory.api.models_temporal import MemoryOutcomeInput
    from server.memory.app.ops import handle_memory_outcome

    monkeypatch.setattr(ch_mod, "get_client", lambda: None)
    inp = MemoryOutcomeInput(
        org="o", namespace="other", memory_id=_V_ROW.memory_id, outcome="positive"
    )
    out = _run_as(None, lambda: handle_memory_outcome(inp))
    assert out.recorded is False
    assert store["usage"] == []


def test_outcome_by_id_in_scope_is_recorded(store, monkeypatch) -> None:
    import server.core.ch as ch_mod
    from server.memory.api.models_temporal import MemoryOutcomeInput
    from server.memory.app.ops import handle_memory_outcome

    class _CH:
        async def query_one(self, sql, params=None):
            return {"evidence_count": 1}

    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    monkeypatch.setattr(
        "server.memory.app.recall_credit.note_closer_from_request", lambda *a, **k: None
    )
    inp = MemoryOutcomeInput(org="o", namespace="n", memory_id=_V_ROW.memory_id, outcome="positive")
    out = _run_as(_pinned("V"), lambda: handle_memory_outcome(inp))
    assert out.recorded is True
    assert [e["event_type"] for e in store["usage"]] == ["evidence"]


def test_run_credit_lookup_carries_the_scope() -> None:
    from server.identity.domain.read_scope import ReadFilters
    from server.tasks.store.runs import live_memories_by_key

    seen: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql, params=None):
            seen.update(sql=sql, params=params)
            return []

    scope = ReadFilters(scope="own_user", user_id="U", session_id=None)
    asyncio.run(live_memories_by_key(_CH(), "o", "n", ["k"], scope=scope))
    assert "user_id = {scope_uid:String}" in seen["sql"]
    assert seen["params"]["scope_uid"] == "U"


class _SqlCH:
    """Records every statement; answers nothing."""

    def __init__(self) -> None:
        self.sql: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.sql.append((sql, dict(params or {})))
        return []


def _scoped_to_u(ch: _SqlCH) -> bool:
    return any("user_id = {scope_uid:String}" in s and p.get("scope_uid") == "U" for s, p in ch.sql)


def test_same_key_supersession_reads_only_the_writers_rows() -> None:
    from server.memory.app.key_supersession import supersede_same_key_rows

    ch = _SqlCH()
    rows = [{"memory_key": "k", "memory_id": "m"}]
    _run_as(
        _pinned("U"),
        lambda: supersede_same_key_rows(
            follows=[], org="o", namespace="n", new_rows=rows, ch=ch, policy="newest_wins"
        ),
    )
    assert _scoped_to_u(ch)


def test_the_value_update_read_stays_in_the_writers_scope() -> None:
    from server.memory.app.value_updates import _peers_codes_first

    ch = _SqlCH()
    _run_as(
        _pinned("U"),
        lambda: _peers_codes_first(
            ch,
            org="o",
            namespace="n",
            memory_type="semantic",
            memory_key="k",
            embedding=[0.1],
            min_cosine=0.5,
        ),
    )
    assert len(ch.sql) == 1 and "JOIN" not in ch.sql[0][0]  # stage A, no candidate
    assert _scoped_to_u(ch)


def _namespace_wide() -> AuthInfo:
    """A service token that reads the whole namespace and writes for many users."""
    return AuthInfo(
        subject="sa:bot", org="o", namespaces=("n",), roles=("writer",), is_service_account=True
    )


def _scoped_to(ch: _SqlCH, user: str) -> bool:
    return any(
        "user_id = {scope_uid:String}" in s and p.get("scope_uid") == user for s, p in ch.sql
    )


def test_same_key_supersession_under_a_namespace_wide_token_reads_only_the_named_users_rows() -> (
    None
):
    """A namespace-wide token writing Bob's `seat` must not see Alice's live row of that key."""
    from server.memory.app.key_supersession import supersede_same_key_rows

    ch = _SqlCH()
    rows = [{"memory_key": "seat", "memory_id": "m-bob", "user_id": "bob"}]
    _run_as(
        _namespace_wide(),
        lambda: supersede_same_key_rows(
            follows=[], org="o", namespace="n", new_rows=rows, ch=ch, policy="newest_wins"
        ),
    )
    assert _scoped_to(ch, "bob")


def test_same_key_supersession_under_a_namespace_wide_token_without_a_user_stays_wide() -> None:
    """A write that names no user keeps today's namespace-wide same-key read."""
    from server.memory.app.key_supersession import supersede_same_key_rows

    ch = _SqlCH()
    rows = [{"memory_key": "seat", "memory_id": "m"}]
    _run_as(
        _namespace_wide(),
        lambda: supersede_same_key_rows(
            follows=[], org="o", namespace="n", new_rows=rows, ch=ch, policy="newest_wins"
        ),
    )
    assert ch.sql and all("scope_uid" not in s for s, _ in ch.sql)


def test_point_write_same_key_batch_under_a_namespace_wide_token_reads_the_named_users_rows() -> (
    None
):
    """memory.set's production batch carries input.user_id, so Bob's write does not see Alice's row."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.key_supersession import supersede_same_key_rows
    from server.memory.app.set_commit import _same_key_batch

    batch = _same_key_batch(
        MemorySetInput(
            org="o", namespace="n", agent="a", user_id="bob", memory_key="seat", value="window"
        ),
        "m-bob",
    )
    ch = _SqlCH()
    _run_as(
        _namespace_wide(),
        lambda: supersede_same_key_rows(
            follows=[], org="o", namespace="n", new_rows=batch, ch=ch, policy="newest_wins"
        ),
    )
    assert _scoped_to(ch, "bob")


def test_update_by_id_supersession_under_a_namespace_wide_token_reads_the_existing_rows_user() -> (
    None
):
    """memory.update_by_id must retire peers of the existing row's user, not the whole namespace."""
    from server.memory.app.update import _revision_supersession

    existing = SimpleNamespace(
        memory_id="m-bob",
        memory_key="seat",
        namespace="n",
        agent="a",
        user_id="bob",
        session_id="-",
        memory_type="semantic",
        pinned=False,
    )
    ch = _SqlCH()
    _run_as(
        _namespace_wide(),
        lambda: _revision_supersession("o", existing, "aisle", [], ch, "newest_wins", []),
    )
    assert _scoped_to(ch, "bob")


def test_value_update_peers_under_a_namespace_wide_token_are_the_named_users_rows() -> None:
    """Bob's value-update pass must not mark Alice's dated fact superseded."""
    from server.memory.app.value_updates import _peers_codes_first

    ch = _SqlCH()
    kw = dict(org="o", namespace="n", min_cosine=0.5, user_id="bob")
    _run_as(
        _namespace_wide(),
        lambda: _peers_codes_first(
            ch, memory_type="semantic", memory_key="k", embedding=[0.1], **kw
        ),
    )
    assert len(ch.sql) == 1
    assert all(
        "user_id = {scope_uid:String}" in s and p.get("scope_uid") == "bob" for s, p in ch.sql
    )


def test_link_value_updates_under_a_namespace_wide_token_reads_the_named_users_peers() -> None:
    """The production path takes the write's user from the new rows, not the token."""
    from server.memory.app.value_updates import link_value_updates

    ch = _SqlCH()
    rows = [
        {
            "memory_id": "m-bob",
            "memory_key": "k",
            "memory_type": "semantic",
            "value": "Prefers window seats",
            "user_id": "bob",
            "status": "active",
        }
    ]
    _run_as(
        _namespace_wide(),
        lambda: link_value_updates(
            org="o",
            namespace="n",
            rows=rows,
            embeddings_by_key={"k": [0.1]},
            agent="a",
            ch=ch,
        ),
    )
    assert any(
        "user_id = {scope_uid:String}" in s and p.get("scope_uid") == "bob" for s, p in ch.sql
    )


def test_recall_echo_keys_are_the_callers_keys(monkeypatch) -> None:
    import server.core.ch as ch_mod
    from server.memory.app.pipeline import _existing_keys_named
    from server.memory.app.pipeline_state import WorkflowState

    ch = _SqlCH()
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    state = WorkflowState(org="o", namespace="n", user_id="U")
    _run_as(_pinned("U"), lambda: _existing_keys_named(state, {"k"}))
    assert _scoped_to_u(ch)


def test_run_retention_touches_only_the_callers_rows() -> None:
    from server.memory.app.run_retention import load_run_rows

    ch = _SqlCH()
    _run_as(_pinned("U"), lambda: load_run_rows(ch, org="o", namespace="n", run_id="r", limit=5))
    assert _scoped_to_u(ch)


def test_bulk_dedup_keeper_is_in_the_callers_session(monkeypatch) -> None:
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app.bulk_set import _bulk_identity_dupes
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_bulk_dedup_scope", "identity")
    auth = AuthInfo(
        subject="sa:bot",
        org="o",
        namespaces=("n",),
        roles=("writer",),
        is_service_account=True,
        read_scope="own_session",
    )
    inp = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="U",
        session_id="S",
        entries=[{"memory_key": "k", "value": "v"}],
    )
    ch = _SqlCH()

    def go() -> Any:
        set_current_auth(auth)
        bind_request_read_filters(
            auth, resolve_read_filters(requested=None, user_id="U", session_id="S", auth=auth)
        )
        return asyncio.run(_bulk_identity_dupes(ch, inp))

    contextvars.Context().run(go)
    sql, params = ch.sql[0]
    assert "session_id = {scope_sid:String}" in sql and params["scope_sid"] == "S"


@pytest.mark.parametrize(
    "op",
    [
        "memory.record.write",
        "decision.record",
        "procedure.record_run",
        "conversation.create",
        "conversation.append",
        "context.offload",
    ],
)
def test_writes_to_tables_keyed_without_a_user_are_refused_when_narrowed(op: str) -> None:
    from server.identity.domain.read_scope import honours_read_scope

    assert not honours_read_scope(op)


def _no_live_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run row is what these tests check; the run's live state, which the fake
    ledgers do not hold, is test_run_begin_state.py's."""
    from server.tasks.app import run_progress

    async def none(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(run_progress, "write_begin_state", none)


@pytest.fixture
def runs(monkeypatch):
    """A run ledger holding V's run `r-v`."""
    from server.tasks.app import run as run_app

    v_run = {"run_id": "r-v", "user_id": "V", "session_id": "-", "agent": "bot"}
    v_run["started_at"] = run_app._now()
    inserted: list[dict[str, Any]] = []

    async def fetch_run(ch, org, ns, run_id):
        return dict(v_run) if run_id == "r-v" else None

    async def insert_runs(ch, rows):
        inserted.extend(rows)

    monkeypatch.setattr(run_app, "get_client", lambda: None)
    monkeypatch.setattr(run_app.runs_store, "fetch_run", fetch_run)
    monkeypatch.setattr(run_app.runs_store, "insert_runs", insert_runs)
    _no_live_state(monkeypatch)
    return inserted


def test_run_begin_on_another_users_run_starts_a_new_run(runs) -> None:
    from server.tasks.api.models_run import RunBeginInput
    from server.tasks.app.run import handle_run_begin

    inp = RunBeginInput(org="o", namespace="n", agent="bot", user_id="U", run_id="r-v", goal="g")
    out = _run_as(_pinned("U"), lambda: handle_run_begin(inp))
    assert out.run_id != "r-v"
    assert [r["run_id"] for r in runs] == [out.run_id] and runs[0]["user_id"] == "U"
    # V itself (and an unbounded caller) re-begins its own run.
    out = _run_as(_pinned("V"), lambda: handle_run_begin(inp.model_copy(update={"user_id": "V"})))
    assert out.run_id == "r-v"


class _KeeperRunsCH:
    """agent_runs as last-write-wins rows and agent_run_claims as a strict
    KeeperMap: a second INSERT of a claim key raises "Node exists"."""

    def __init__(self) -> None:
        self.claims: dict[str, dict[str, str]] = {}

    async def query_one(self, sql: str, params: Any = None) -> Any:
        if "system.tables" in sql:
            return {"engine": "KeeperMap"}
        return self.claims.get(params["k"])

    async def execute(self, sql: str, params: Any = None) -> None:
        await asyncio.sleep(0)
        if "DELETE" in sql:
            self.claims.pop(params["k"], None)
            return
        if params["k"] in self.claims:
            raise RuntimeError("Code: 999. Coordination::Exception: Node exists")
        self.claims[params["k"]] = {"user_id": params["uid"], "session_id": params["sid"]}


@pytest.fixture
def keeper_runs(monkeypatch):
    """A Keeper-backed run ledger whose existence check yields, so two begins
    both see the run absent before either writes."""
    from server.tasks.app import run as run_app

    ch = _KeeperRunsCH()
    final: dict[str, dict[str, Any]] = {}

    async def fetch_run(ch, org, ns, run_id):
        row = final.get(run_id)
        await asyncio.sleep(0)
        return row

    async def insert_runs(ch, rows):
        final.update({r["run_id"]: dict(r) for r in rows})

    monkeypatch.setattr(run_app, "get_client", lambda: ch)
    monkeypatch.setattr(run_app.runs_store, "_claims_atomic", None, raising=False)
    monkeypatch.setattr(run_app.runs_store, "fetch_run", fetch_run)
    monkeypatch.setattr(run_app.runs_store, "insert_runs", insert_runs)
    _no_live_state(monkeypatch)
    return final


async def _begin_as(auth: AuthInfo, user: str, goal: str) -> str:
    from server.tasks.api.models_run import RunBeginInput
    from server.tasks.app.run import handle_run_begin

    set_current_auth(auth)
    bind_request_read_filters(
        auth, resolve_read_filters(requested=None, user_id=None, session_id=None, auth=auth)
    )
    inp = RunBeginInput(
        org="o", namespace="n", agent="bot", user_id=user, run_id="shared", goal=goal
    )
    return (await handle_run_begin(inp)).run_id


def test_concurrent_begins_on_one_run_id_keep_both_runs(keeper_runs) -> None:
    async def both() -> list[str]:
        return list(
            await asyncio.gather(
                _begin_as(_pinned("U"), "U", "U's goal"), _begin_as(_pinned("V"), "V", "V's goal")
            )
        )

    ids = contextvars.Context().run(lambda: asyncio.run(both()))
    assert ids.count("shared") == 1 and len(set(ids)) == 2
    for run_id, user in zip(ids, ("U", "V"), strict=True):
        assert keeper_runs[run_id]["user_id"] == user
        assert keeper_runs[run_id]["goal"] == f"{user}'s goal"


def test_a_re_sent_begin_keeps_its_claimed_run_id(keeper_runs) -> None:
    async def twice() -> list[str]:
        return [await _begin_as(_pinned("U"), "U", "g"), await _begin_as(_pinned("U"), "U", "g")]

    assert contextvars.Context().run(lambda: asyncio.run(twice())) == ["shared", "shared"]


def test_a_wide_caller_does_not_take_a_narrowed_users_claim(keeper_runs) -> None:
    wide = AuthInfo(
        subject="sa:bot", org="o", namespaces=("n",), roles=("writer",), is_service_account=True
    )

    async def go() -> list[str]:
        return list(
            await asyncio.gather(_begin_as(_pinned("U"), "U", "g"), _begin_as(wide, "-", "g"))
        )

    ids = contextvars.Context().run(lambda: asyncio.run(go()))
    assert ids.count("shared") == 1 and len(set(ids)) == 2
    for run_id, user in zip(ids, ("U", "-"), strict=True):
        assert keeper_runs[run_id]["user_id"] == user


def test_a_wide_caller_later_starts_a_new_run_on_a_narrowed_users_run(keeper_runs) -> None:
    """After U's begin has released its claim, the row check applies the claim's
    rule: a begin re-opens only its own user's run, so the wide caller gets a fresh id."""
    wide = AuthInfo(
        subject="sa:bot", org="o", namespaces=("n",), roles=("writer",), is_service_account=True
    )

    async def go() -> tuple[str, str, str]:
        first = await _begin_as(_pinned("U"), "U", "g")
        other = await _begin_as(wide, "-", "g")
        same_user = await _begin_as(wide, "U", "g")
        return first, other, same_user

    first, other, same_user = contextvars.Context().run(lambda: asyncio.run(go()))
    assert first == "shared" and other != "shared" and same_user == "shared"
    assert keeper_runs["shared"]["user_id"] == "U"


def test_run_complete_on_another_users_run_is_not_found(runs) -> None:
    from server.core.errors import NotFoundError
    from server.tasks.api.models_run import RunCompleteInput
    from server.tasks.app.run import handle_run_complete

    inp = RunCompleteInput(org="o", namespace="n", run_id="r-v", status="completed")
    with pytest.raises(NotFoundError) as foreign:
        _run_as(_pinned("U"), lambda: handle_run_complete(inp))
    with pytest.raises(NotFoundError) as missing:
        _run_as(_pinned("U"), lambda: handle_run_complete(inp.model_copy(update={"run_id": "x"})))
    assert str(foreign.value).replace("r-v", "x") == str(missing.value)
    assert runs == []


def test_set_from_messages_skips_its_record_projection_when_narrowed(monkeypatch) -> None:
    from server.memory.app import records
    from server.memory.app.inline_records import _write_inline_record_projection

    written: list[Any] = []

    async def record_write(inp):
        written.append(inp)

    async def schema_register(inp):
        return None

    monkeypatch.setattr(records, "handle_memory_record_write", record_write)
    monkeypatch.setattr(records, "handle_memory_schema_register", schema_register)
    inp = SimpleNamespace(
        org="o", namespace="n", agent="a", user_id="U", session_id="-", memory_key="k"
    )

    def project() -> Any:
        return _write_inline_record_projection(inp, {"f": "x"}, {"f": "string"}, evidence_ids=[])

    assert _run_as(_pinned("U"), project) is False
    assert written == []
    assert _run_as(None, project) is True
    assert [w.memory_key for w in written] == ["k"]


_V_PINNED_ROW = {
    "memory_id": "v1",
    "memory_key": "v-fact",
    "value": "V lives in Oslo",
    "pinned": 1,
    "agent": "bot",
    "user_id": "V",
    "session_id": "-",
    "run_id": "-",
    "valid_at": None,
    "dist": 0.05,
    "scope_tags": [],
}


def _type(r: dict[str, Any]) -> str:
    return str(r.get("memory_type") or "semantic")


def _ident_only(r: dict[str, Any]) -> dict[str, Any]:
    return {k: r[k] for k in ("agent", "user_id", "session_id", "memory_key", "dist")}


def _vector_type(r: dict[str, Any]) -> str:
    """The type on the row's embedding row; it can disagree with the memory row's."""
    return str(r.get("vector_type") or _type(r))


class _NamespaceCH(_SqlCH):
    """Answers the peer statements from `rows` (the namespace) the way ClickHouse
    would: a scoped statement sees only U's rows, each statement keeps its own
    LIMIT, stage B returns the ids it is asked for."""

    rows: list[dict[str, Any]] = []

    async def query_all(self, sql, params=None):
        await super().query_all(sql, params)
        p = params or {}
        rows = sorted(self.rows, key=lambda r: r["dist"])
        if "scope_uid" in sql:
            rows = [r for r in rows if r["user_id"] == p.get("scope_uid")]
        if "m.pinned = 1" in sql:  # every pinned memory row of the type, by distance
            pinned = [r for r in rows if r["pinned"] and _type(r) == "semantic"]
            return [r for r in pinned if r["dist"] <= 0.3][:10]
        if "IN {ids:" in sql:  # stage B filters the type
            ids = {tuple(i) for i in p["ids"]}
            return [
                r
                for r in self.rows
                if tuple(_ident_only(r).values())[:4] in ids and _type(r) == p.get("mt")
            ]
        if "LIMIT {k:UInt32}" in sql:  # stage A ranks every vector, any type
            if "memory_type = {mt:String}" in sql:  # a vector-side type filter
                rows = [r for r in rows if _vector_type(r) == p.get("mt")]
            return [_ident_only(r) for r in rows[: int(p["k"])]]
        return []


class _PinnedV(_NamespaceCH):
    """The namespace holds only V's pinned row, close to the write."""

    rows = [_V_PINNED_ROW]


def _check_on_commit(
    monkeypatch,
    ch: _SqlCH,
    memory_type: str = "semantic",
    value: str = "U lives in Lisbon",
    user_id: str = "-",
    key: str = "k",
) -> Any:
    from server.memory.app import conflicts

    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    return conflicts.check_on_commit(
        write_scope=EVERYWHERE_KEY,
        org="o",
        namespace="n",
        agent="bot",
        memory_type=memory_type,
        memory_key=key,
        new_value=value,
        new_user_id=user_id,
        new_embedding=[0.1, 0.2],
        resolved_threshold=0.85,
        resolved_duplicate_threshold=0.9,
        resolved_policy="auto_reinforce",
        allowlisted_keys={},
    )


def _bulk_verdicts(
    monkeypatch,
    ch: _SqlCH,
    auth: AuthInfo | None,
    *,
    facts: int = 2,
    memory_type: str = "semantic",
    value: str = "U lives in Lisbon",
    user_id: str = "U",
) -> list[Any]:
    """`facts` facts of `user_id` (keys k0, k1, ...) through the bulk write's conflict
    check, with the policy, thresholds and allow-list `_check_on_commit` passes."""
    from server.memory.app import bulk_set, conflicts

    async def no_allowlist(*_a: Any) -> dict[str, tuple[str, str]]:
        return {}

    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    monkeypatch.setattr(conflicts, "_allowlisted_keys", no_allowlist)
    put = SimpleNamespace(
        org="o",
        namespace="n",
        agent="bot",
        user_id=user_id,
        session_id="-",
        run_id="-",
        valid_at=None,
    )
    metas = [
        (SimpleNamespace(memory_type=memory_type, memory_key=f"k{i}", valid_at=None), value)
        + ([], None, None)
        for i in range(facts)
    ]
    row = {"default_conflict_policy": "auto_reinforce", "duplicate_threshold": 0.9}
    out = _run_as(
        auth,
        lambda: bulk_set._bulk_conflict_verdicts(
            put,
            [{"memory_type": memory_type}] * facts,
            metas,
            [(i, None, None, None) for i in range(facts)],
            [[0.1, 0.2]] * facts,
            floors={memory_type: (0.85, 0.3)},
            ns_row=row,
        ),
    )
    return [out[i] for i in range(facts)]


def test_conflict_peers_are_the_writers_and_a_foreign_pinned_row_still_blocks(
    monkeypatch,
) -> None:
    ch = _PinnedV()
    out = _run_as(_pinned("U"), lambda: _check_on_commit(monkeypatch, ch, user_id="U"))
    stage_a = [s for s, _ in ch.sql if "LIMIT {k:UInt32}" in s]
    # The writer's own stage A and, beside it, the namespace's pinned rows, unscoped.
    assert ["scope_uid" in s for s in stage_a] == [True]
    pinned = [s for s, _ in ch.sql if "m.pinned = 1" in s]
    assert len(pinned) == 1 and "scope_uid" not in pinned[0]
    assert out.verdict == "rejected" and out.pinned_blocker_id == "v1"
    assert all(p.memory_id != "v1" for p in out.peers), "the foreign row is never named"


def test_a_namespace_wide_write_naming_no_user_runs_no_separate_pinned_statement(
    monkeypatch,
) -> None:
    ch = _PinnedV()
    out = _run_as(None, lambda: _check_on_commit(monkeypatch, ch))
    assert len([s for s, _ in ch.sql if "LIMIT {k:UInt32}" in s]) == 1
    assert out.verdict == "rejected" and out.pinned_blocker_id == "v1"


def test_a_write_naming_its_user_reads_its_rows_and_is_still_blocked_by_a_pin(
    monkeypatch,
) -> None:
    """A namespace-wide token writing for U reads U's rows and, beside them, the
    namespace's pinned ones: V's pin still refuses a close different value, and a
    restatement of it is written as U's row."""
    ch = _PinnedV()
    out = _run_as(None, lambda: _check_on_commit(monkeypatch, ch, user_id="U"))
    stage_a = [s for s, _ in ch.sql if "LIMIT {k:UInt32}" in s]
    assert ["scope_uid" in s for s in stage_a] == [True]
    assert out.verdict == "rejected" and out.pinned_blocker_id == "v1"
    restated = _run_as(
        None,
        lambda: _check_on_commit(monkeypatch, _PinnedV(), value="V lives in Oslo", user_id="U"),
    )
    assert restated.verdict == "clear"


def test_a_narrowed_writer_restating_a_foreign_pin_is_refused(monkeypatch) -> None:
    """Under a token bounded to U, a restatement of V's pinned value answers as any
    close write does, so the answer does not tell which value V pinned."""
    out = _run_as(
        _pinned("U"),
        lambda: _check_on_commit(monkeypatch, _PinnedV(), value="V lives in Oslo", user_id="U"),
    )
    assert out.verdict == "rejected"


def test_a_definition_is_judged_against_no_peer(monkeypatch) -> None:
    # A definition issues no peer read, so no row, pinned or not, blocks or flags it.
    ch = _PinnedV()
    out = _run_as(None, lambda: _check_on_commit(monkeypatch, ch, "definition"))
    assert (out.verdict, out.peers, out.review) == ("clear", [], False)
    assert ch.sql == []


def _own_row(i: int) -> dict[str, Any]:
    return {
        **_V_PINNED_ROW,
        "memory_id": f"u{i}",
        "memory_key": f"u-fact-{i}",
        "value": f"U lives in Lisbon, note number {i}",
        "pinned": 0,
        "user_id": "U",
        "dist": 0.01,
        "scope_tags": [],
    }


class _CloserOwnRows(_NamespaceCH):
    """Ten of U's own rows sit closer to the write than V's pinned row, so a
    statement that keeps only the 10 nearest drops V's row."""

    rows = [_own_row(i) for i in range(10)] + [_V_PINNED_ROW]


class _ManyCloserOwnRows(_NamespaceCH):
    """40 of U's own rows sit closer than V's pinned row: more than any nearest-N window."""

    rows = [_own_row(i) for i in range(40)] + [_V_PINNED_ROW]


class _PinnedRowWithAnotherTypesVector(_NamespaceCH):
    """V's live pinned memory row is semantic, its embedding row says episodic: the
    memory row decides the type, so it still blocks a semantic write."""

    rows = [{**_V_PINNED_ROW, "vector_type": "episodic"}]


class _CloserOwnRowsOfBothTypes(_NamespaceCH):
    """Ten of U's semantic rows and 22 of its episodic rows sit closer than V's pinned
    semantic row: stage A's first window (32, any type) holds none of V's row."""

    rows = (
        [_own_row(i) for i in range(10)]
        + [{**_own_row(100 + i), "memory_type": "episodic", "dist": 0.02} for i in range(22)]
        + [_V_PINNED_ROW]
    )


@pytest.mark.parametrize(
    "namespace_rows",
    [
        _CloserOwnRows,
        _ManyCloserOwnRows,
        _CloserOwnRowsOfBothTypes,
        _PinnedRowWithAnotherTypesVector,
    ],
)
@pytest.mark.parametrize("token", ["bounded to U", "namespace-wide"])
def test_bulk_and_single_both_reject_a_write_close_to_a_foreign_pinned_row(
    monkeypatch, namespace_rows: type[_NamespaceCH], token: str
) -> None:
    """A write for U, under a token bounded to U or a namespace-wide one naming U, is
    refused by V's close pinned row, alone and as each fact of a bulk write."""
    ch = namespace_rows()
    auth = _pinned("U") if token == "bounded to U" else None
    single = _run_as(auth, lambda: _check_on_commit(monkeypatch, ch, user_id="U"))
    for bulk in _bulk_verdicts(monkeypatch, ch, auth):
        assert single.verdict == bulk.verdict == "rejected"
        assert single.pinned_blocker_id == bulk.pinned_blocker_id == "v1"
    assert not [s for s, _ in ch.sql if "qidx" in s]


class _OwnPinnedRowBeyondTen(_NamespaceCH):
    """Ten of U's rows sit nearest, U's own pinned row is the 11th."""

    rows = [_own_row(i) for i in range(10)] + [
        {**_own_row(10), "memory_id": "u-pinned", "pinned": 1, "dist": 0.05}
    ]


class _OwnPinnedRowBeyondTenAndVs(_NamespaceCH):
    rows = _OwnPinnedRowBeyondTen.rows + [{**_V_PINNED_ROW, "dist": 0.06}]


def test_a_narrowed_writers_own_rows_get_the_namespace_wide_verdict(monkeypatch) -> None:
    """The pinned arm adds only other users' pinned rows: the writer's own pinned
    row past its 10 places does not block, as it does not for a namespace-wide
    writer; V's pinned row still does."""
    wide = _run_as(None, lambda: _check_on_commit(monkeypatch, _OwnPinnedRowBeyondTen()))
    own = _run_as(
        _pinned("U"), lambda: _check_on_commit(monkeypatch, _OwnPinnedRowBeyondTen(), user_id="U")
    )
    assert own.verdict == wide.verdict != "rejected"
    assert [p.memory_id for p in own.peers] == [p.memory_id for p in wide.peers]
    out = _run_as(
        _pinned("U"),
        lambda: _check_on_commit(monkeypatch, _OwnPinnedRowBeyondTenAndVs(), user_id="U"),
    )
    assert out.verdict == "rejected" and out.pinned_blocker_id == "v1"

    for bulk in _bulk_verdicts(monkeypatch, _OwnPinnedRowBeyondTen(), _pinned("U")):
        assert bulk.verdict == own.verdict
        assert [p.memory_id for p in bulk.peers] == [p.memory_id for p in own.peers]


def test_a_fact_whose_peers_are_passed_in_runs_no_pinned_statement(monkeypatch) -> None:
    """The Postgres authority's peer rows carry their pinned arm (`trim_peers`)."""
    from server.memory.app import conflicts

    ch = _PinnedV()
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)

    def check() -> Any:
        return conflicts.check_on_commit(
            write_scope=EVERYWHERE_KEY,
            new_user_id="U",
            org="o",
            namespace="n",
            agent="bot",
            memory_type="semantic",
            memory_key="k",
            new_value="U lives in Lisbon",
            new_embedding=[0.1, 0.2],
            candidate_rows=[dict(_V_PINNED_ROW)],
            resolved_threshold=0.85,
            resolved_policy="auto_reinforce",
            allowlisted_keys={},
        )

    out = _run_as(_pinned("U"), check)
    assert ch.sql == []
    assert out.verdict == "rejected" and out.pinned_blocker_id == "v1"
    assert all(p.memory_id != "v1" for p in out.peers)


def _peer_row(key: str, value: str, dist: float, **more: Any) -> dict[str, Any]:
    return {
        **_V_PINNED_ROW,
        "memory_id": key,
        "memory_key": key,
        "value": value,
        "pinned": 0,
        "user_id": "U",
        "dist": dist,
        "scope_tags": [],
        **more,
    }


# (token, the write's user, its type, the namespace's rows, each fact's verdict)
_BOB = "bob"
_PEER_CASES: dict[str, tuple[Any, str, str, list[dict[str, Any]], str]] = {
    "merge into a near peer": (
        None,
        "-",
        "semantic",
        [_peer_row("p", "U lives in Lisbon", 0.05)],
        "merge",
    ),
    "conflict": (None, "-", "semantic", [_peer_row("p", "U lives in Porto", 0.12)], "conflict"),
    "duplicate past the duplicate threshold": (
        None,
        "-",
        "semantic",
        [_peer_row("p", "U really lives in Lisbon", 0.02)],
        "duplicate",
    ),
    "a narrowed writer refused by another user's pin": (
        _pinned("U"),
        "U",
        "semantic",
        [_V_PINNED_ROW],
        "rejected",
    ),
    "a narrowed writer's decision beside another user's pinned decision": (
        _pinned("U"),
        "U",
        "decision",
        [
            {**_V_PINNED_ROW, "memory_type": "decision"},
            _peer_row("p", "U decided on Porto", 0.1, memory_type="decision"),
        ],
        "conflict",
    ),
    "a namespace-wide token writing for a named user": (
        None,
        _BOB,
        "semantic",
        [_peer_row("p", "U lives in Lisbon", 0.01, user_id="alice")],
        "clear",
    ),
}


def _peer_statements(ch: _SqlCH, key: str) -> list[tuple[str, dict[str, Any]]]:
    """The statements that read fact `key`'s peers, in a stable order (the stage A and
    pinned reads run together)."""
    return sorted(((s, p) for s, p in ch.sql if p.get("self_key") == key), key=lambda sp: sp[0])


@pytest.mark.parametrize("case", sorted(_PEER_CASES))
def test_each_bulk_fact_reads_its_peers_and_is_judged_as_its_memory_set_call(
    monkeypatch, case: str
) -> None:
    """Two facts of one bulk call: each issues the peer statements, with the same
    parameters, that its own memory.set call issues, and gets the same answer."""
    auth, user, memory_type, rows, verdict = _PEER_CASES[case]
    namespace = type("_Rows", (_NamespaceCH,), {"rows": rows})
    ch = namespace()
    bulk = _bulk_verdicts(monkeypatch, ch, auth, memory_type=memory_type, user_id=user)
    assert not [s for s, _ in ch.sql if "qidx" in s]
    for i, got in enumerate(bulk):
        key = f"k{i}"
        read = _peer_statements(ch, key)
        single_ch = namespace()
        single = _run_as(
            auth,
            lambda ch=single_ch, key=key: _check_on_commit(
                monkeypatch, ch, memory_type, user_id=user, key=key
            ),
        )
        assert read and read == _peer_statements(single_ch, key)
        assert (got.verdict, got.pinned_blocker_id, got.review) == (
            single.verdict,
            single.pinned_blocker_id,
            single.review,
        )
        assert [p.memory_id for p in got.peers] == [p.memory_id for p in single.peers]
        assert got.verdict == verdict
        if memory_type == "decision":  # its in-scope peers alone decide it
            assert got.pinned_blocker_id is None
            assert not [s for s, _ in read if "m.pinned = 1" in s]
        if user == _BOB:
            stage_a = [p.get("scope_uid") for s, p in read if "LIMIT {k:UInt32}" in s]
            assert stage_a == [_BOB]


def _head(r: dict[str, Any]) -> dict[str, Any]:
    """A fixture row as its Postgres head holds it: its tags in place of the scope tags
    a peer statement selects, no distance."""
    row = {k: v for k, v in r.items() if k not in ("dist", "scope_tags", "vector_type")}
    return {
        **row,
        "org": "o",
        "namespace": "n",
        "memory_type": _type(r),
        "status": "active",
        "tags": list(r.get("scope_tags") or []),
        "tombstoned_at": None,
        "redacted_at": None,
        "sensitivity": "",
    }


def _set_verdict(
    monkeypatch, ch: _SqlCH, auth: AuthInfo | None, memory_type: str, user_id: str
) -> tuple[Any, ...]:
    """A memory.set's conflict verdict (`_set_conflict_verdict`) on fact k, as the
    verdict, its blocker, its review mark and its peers, or the 409's detail."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import conflicts, set_commit
    from server.memory.domain.conflicts import WriteConfig

    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    input = MemorySetInput(
        org="o",
        namespace="n",
        agent="bot",
        user_id=user_id,
        memory_key="k",
        memory_type=memory_type,
        value="U lives in Lisbon",
    )
    w = set_commit._SetWrite(
        input=input, version=1, retyped_from="", existing=None, expires_at=None
    )
    w.serialized_value, w.embedding, w.memory_id = input.value, [0.1, 0.2], "new"

    async def config() -> WriteConfig:
        return WriteConfig(
            threshold=0.85, duplicate_threshold=0.9, policy="auto_reinforce", allowlisted={}
        )

    async def verdict() -> tuple[Any, ...]:
        try:
            _cfg, result, peers, _dry = await set_commit._set_conflict_verdict(w, config())
        except HTTPException as e:
            return (e.status_code, e.detail)
        ids = [p.memory_id for p in result.peers]
        return (result.verdict, result.pinned_blocker_id, result.review, ids, peers)

    return _run_as(auth, verdict)


@pytest.mark.parametrize("case", sorted(_PEER_CASES))
def test_a_postgres_sets_verdict_reads_its_peers_rows_from_the_heads(
    monkeypatch, case: str
) -> None:
    """Under Postgres a set's verdict reads its peers' rows from the heads, never again from
    ClickHouse after the vector scan, and answers what the ClickHouse rows give. The two
    cases with no scoped candidate inside the reach (another user's pin, another user's row
    under a namespace-wide token) read no head: they check only that the verdicts match."""
    from server.core import pg
    from server.memory.store import pg_memory

    auth, user, memory_type, rows, _verdict = _PEER_CASES[case]
    namespace = type("_Rows", (_NamespaceCH,), {"rows": rows})
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = namespace()
    clickhouse = _set_verdict(monkeypatch, ch, auth, memory_type, user)
    reread = [tuple(i) for s, p in ch.sql if "IN {ids:" in s for i in p["ids"]]

    heads = {(r["agent"], r["user_id"], r["session_id"], r["memory_key"]): r for r in rows}
    asked: list[tuple[str, ...]] = []

    async def heads_by_keys(keys: list[tuple[str, ...]], **_kw: Any) -> dict[Any, Any]:
        asked.extend(k[2:] for k in keys)
        return {k: _head(heads[k[2:]]) for k in keys if k[2:] in heads}

    async def erased_ids(*_a: Any) -> set[str]:
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(pg_memory, "erased_ids", erased_ids)
    ch = namespace()
    postgres = _set_verdict(monkeypatch, ch, auth, memory_type, user)

    assert not [s for s, _ in ch.sql if "IN {ids:" in s], "no peer row is read from ClickHouse"
    assert asked == reread, "the heads of the rows ClickHouse would have read again"
    assert postgres == clickhouse


class _NoLivePeers(_SqlCH):
    """Every vector is close, and none has a live row."""

    async def query_all(self, sql, params=None):
        await super().query_all(sql, params)
        if "LIMIT {k:UInt32}" not in sql:
            return []
        vector = {"agent": "bot", "user_id": "-", "session_id": "-", "dist": 0.01}
        return [{**vector, "memory_key": f"x{j}"} for j in range((params or {})["k"])]


def test_each_bulk_fact_with_no_live_peer_reads_its_candidates_once(monkeypatch) -> None:
    """One read of the candidates' vectors and one of their rows per fact: no second
    stage A and no join over the scope."""
    from server.settings import settings

    ch = _NoLivePeers()
    _bulk_verdicts(monkeypatch, ch, None, user_id="-")
    k = settings.memory_conflict_candidates_max
    for key in ("k0", "k1"):
        read = _peer_statements(ch, key)
        stage_a = [p["k"] for s, p in read if "LIMIT {k:UInt32}" in s]
        stage_b = [len(p["ids"]) for s, p in read if "IN {ids:" in s]
        assert stage_a == [k] and stage_b == [k]
        assert not [s for s, _ in read if "JOIN loom.memory_embeddings" in s]
    assert not [s for s, _ in ch.sql if "qidx" in s]


def test_request_narrowed_follows_the_bound_scope() -> None:
    from server.identity.app.request_scope import request_narrowed

    async def narrowed() -> bool:
        return request_narrowed()

    assert _run_as(None, narrowed) is False
    assert _run_as(_pinned("U"), narrowed) is True


def test_a_re_sent_begin_without_a_keeper_lands_on_the_same_run(monkeypatch) -> None:
    """No atomic claim: a narrowed caller's new id becomes its own server-made id. A
    re-sent begin (the first's answer was lost) gets that same id and re-opens the
    run, so the ledger holds one run, not two; another user asking for the same id
    gets a different one."""
    from server.tasks.app import run as run_app

    final: dict[str, dict[str, Any]] = {}

    async def fetch_run(ch, org, ns, run_id):
        return final.get(run_id)

    async def insert_runs(ch, rows):
        final.update({r["run_id"]: dict(r) for r in rows})

    async def no_claim(*_a, **_k):
        return run_app.runs_store.NoClaim.UNAVAILABLE

    monkeypatch.setattr(run_app, "get_client", lambda: None)
    monkeypatch.setattr(run_app.runs_store, "fetch_run", fetch_run)
    monkeypatch.setattr(run_app.runs_store, "insert_runs", insert_runs)
    monkeypatch.setattr(run_app.runs_store, "claim_run", no_claim)
    _no_live_state(monkeypatch)

    first = asyncio.run(_begin_as(_pinned("U"), "U", "g"))
    again = asyncio.run(_begin_as(_pinned("U"), "U", "g"))
    other = asyncio.run(_begin_as(_pinned("V"), "V", "g"))
    assert first == again != "shared"
    assert other not in (first, "shared")
    assert sorted(final) == sorted({first, other})


def test_a_begin_re_sent_after_the_keeper_returns_re_opens_its_own_run(monkeypatch) -> None:
    """The first begin had no claim and went to the caller's own id; its answer was
    lost and the Keeper came back before the retry. The retry wins the claim on the
    requested id but re-opens the first run: same id, same start, one ledger row."""
    from server.tasks.app import run as run_app

    final: dict[str, dict[str, Any]] = {}
    claims = iter(
        [
            run_app.runs_store.NoClaim.UNAVAILABLE,
            run_app.runs_store.RunClaim(won=True, user_id="U", session_id="-"),
        ]
    )

    async def fetch_run(ch, org, ns, run_id):
        return final.get(run_id)

    async def insert_runs(ch, rows):
        final.update({r["run_id"]: dict(r) for r in rows})

    async def claim(*_a, **_k):
        return next(claims)

    async def delete_claim(*_a, **_k):
        return None

    monkeypatch.setattr(run_app, "get_client", lambda: None)
    monkeypatch.setattr(run_app.runs_store, "fetch_run", fetch_run)
    monkeypatch.setattr(run_app.runs_store, "insert_runs", insert_runs)
    monkeypatch.setattr(run_app.runs_store, "claim_run", claim)
    monkeypatch.setattr(run_app.runs_store, "delete_claim", delete_claim)
    _no_live_state(monkeypatch)

    first = asyncio.run(_begin_as(_pinned("U"), "U", "g"))
    started = final[first]["started_at"]
    again = asyncio.run(_begin_as(_pinned("U"), "U", "g"))
    assert again == first != "shared"
    assert list(final) == [first]
    assert final[first]["started_at"] == started


def test_fallback_run_ids_do_not_collide_across_a_separator_in_the_identity() -> None:
    from server.tasks.api.models_run import RunBeginInput
    from server.tasks.app.run import _own_run_id

    def own(user: str, session: str) -> str:
        inp = RunBeginInput(
            org="o", namespace="n", agent="a", user_id=user, session_id=session, goal="g"
        )
        return _own_run_id(inp, "req")

    assert own("u\x1fs", "t") != own("u", "s\x1ft")
