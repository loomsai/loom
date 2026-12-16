"""Unit: memory.search_trace_log read handler.

Maps loom.search_trace_log rows to the wire model, applies the optional
agent / run_id filters + time window, and says why an answer is empty. Uses a
stub CH client (no server)."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.memory.api.models_search import SearchTraceLogInput, SearchTraceLogOutput
from server.memory.app.search import trace as ms
from server.settings import settings

_ROW = {
    "ts": datetime(2026, 7, 9, 12, 0, 0),
    "agent": "clickgap",
    "query": "copy on write mutation",
    "returned_keys": ["k1", "k2"],
    "returned_scores": [0.9, 0.4],
    "top_k": 5,
    "result_count": 2,
    "abstain": 0,
    "retrieval_risk": "low",
    "embedding_model": "text-embedding-3-large",
    "latency_ms": 42,
    "run_id": "pr_1",
    "operation": "memory.ask",
}


class _FakeCH:
    """Answers `rows` to the one statement the handler issues and counts every call; it
    has no other method, so a second kind of statement fails the test that makes it."""

    def __init__(self, rows: list[dict] | None = None):
        self.sql = ""
        self.params: dict = {}
        self.calls = 0
        self.rows = [_ROW] if rows is None else rows

    async def query_all(self, sql, params=None):
        self.calls += 1
        self.sql = sql
        self.params = params or {}
        return self.rows


async def test_search_trace_log_maps_rows_and_filters(monkeypatch):
    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)

    out = await ms.handle_memory_search_trace_log(
        SearchTraceLogInput(
            org="o",
            namespace="n",
            since_hours=6,
            agent="clickgap",
            run_id="pr_1",
            limit=10,
        )
    )

    assert len(out.rows) == 1
    r = out.rows[0]
    assert r.returned_keys == ["k1", "k2"]
    assert r.returned_scores == [0.9, 0.4]
    assert r.result_count == 2
    assert r.abstain is False
    assert r.run_id == "pr_1"
    assert r.latency_ms == 42
    assert r.operation == "memory.ask"
    assert "operation" in fake.sql
    # Optional filters + window bind into the query.
    assert "run_id = {rid:String}" in fake.sql and fake.params["rid"] == "pr_1"
    assert "agent = {agent:String}" in fake.sql and fake.params["agent"] == "clickgap"
    assert fake.params["h"] == 6


def _as(monkeypatch, subject: str, *, admin: bool) -> None:
    from server.auth import authz
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject=subject,
            org="o",
            namespaces=("n",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )

    async def _row_in_scope(org, ns, role=Role.VIEWER, *, hides_answer=True):
        return admin or role.value <= Role.VIEWER.value

    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)


async def test_a_reader_sees_only_the_rows_stamped_for_it(monkeypatch):
    """The filter is the server-stamped actor, whatever `agent` the body names; the dashboard's
    history page (no agent) still shows the person their own searches."""
    from server.auth.context import set_current_auth

    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    _as(monkeypatch, "alice", admin=False)
    try:
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    assert "actor IN {actors:Array(String)}" in fake.sql
    assert fake.params["actors"] == ["human:alice"]


async def test_a_namespace_admin_sees_every_row(monkeypatch):
    from server.auth.context import set_current_auth

    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    _as(monkeypatch, "ops", admin=True)
    try:
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    assert "actor" not in fake.params


def test_the_trace_row_stamps_the_reader(monkeypatch):
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import telemetry
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="bot", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
        )
    )
    try:
        row = telemetry._build_trace_row(
            MemorySearchInput(org="o", namespace="n", agent="someone-else", query="q"),
            None,
            None,
            5,
        )
    finally:
        set_current_auth(None)
    assert row["actor"] == "process:bot" and row["agent"] == "someone-else"


async def test_every_spelling_of_the_reader_reads_one_history(monkeypatch):
    """A person signed in by login handle sees the searches recorded under their email too
    (the directory ties the two, as grants fold them)."""
    import server.auth.aliases as aliases
    from server.auth.context import set_current_auth

    async def _aliases(org, subject, **_):
        return [subject, "alice@x.com"] if subject == "alice" else [subject]

    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    _as(monkeypatch, "alice", admin=False)
    try:
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    assert fake.params["actors"] == ["human:alice", "human:alice@x.com"]


async def _read(
    monkeypatch, *, log_on: bool, admin: bool, rows: list[dict], subject: str = "alice"
) -> tuple[SearchTraceLogOutput, _FakeCH]:
    """One read as `subject` (an admin of the namespace or a viewer) on a deployment whose
    log is on or off, against a table holding `rows` for that caller."""
    from server.auth.context import set_current_auth

    fake = _FakeCH(rows)
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    monkeypatch.setattr(settings, "search_trace_log_enabled", log_on)
    _as(monkeypatch, subject, admin=admin)
    try:
        out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    return out, fake


async def test_an_empty_answer_with_the_log_off_says_log_off(monkeypatch):
    """The setting is the cause whoever asks: an admin, a reader, and a caller with no
    recorded actor (the early return) all read `log_off`."""
    admin, _ = await _read(monkeypatch, log_on=False, admin=True, rows=[])
    reader, _ = await _read(monkeypatch, log_on=False, admin=False, rows=[])
    nobody, _ = await _read(monkeypatch, log_on=False, admin=False, rows=[], subject="")
    assert admin.rows == reader.rows == nobody.rows == []
    assert admin.empty_reason == reader.empty_reason == nobody.empty_reason == "log_off"


async def test_a_reader_with_no_rows_and_the_log_on_reads_own_rows_only(monkeypatch):
    """Both for the read filtered to the caller's actors and for the early return of a
    caller with no recorded actor."""
    filtered, fake = await _read(monkeypatch, log_on=True, admin=False, rows=[])
    assert "actor IN {actors:Array(String)}" in fake.sql
    assert (filtered.rows, filtered.empty_reason) == ([], "own_rows_only")

    early, fake = await _read(monkeypatch, log_on=True, admin=False, rows=[], subject="")
    assert fake.calls == 0
    assert (early.rows, early.empty_reason) == ([], "own_rows_only")


async def test_an_admin_with_the_log_on_and_no_rows_reads_no_reason(monkeypatch):
    out, _ = await _read(monkeypatch, log_on=True, admin=True, rows=[])
    assert (out.rows, out.empty_reason) == ([], "")


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("log_on", [True, False])
async def test_rows_carry_no_reason(monkeypatch, log_on: bool, admin: bool):
    """Rows recorded before the log was turned off are still served, and an answer that
    holds rows names no reason for being empty."""
    out, _ = await _read(monkeypatch, log_on=log_on, admin=admin, rows=[_ROW])
    assert len(out.rows) == 1
    assert out.empty_reason == ""


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("log_on", [True, False])
@pytest.mark.parametrize("rows", [[], [_ROW]])
async def test_the_reason_adds_no_statement(monkeypatch, log_on: bool, admin: bool, rows):
    """The reason comes from the setting, the role check the handler already makes and the
    row count: the read stays one statement, and the early return stays none."""
    _, fake = await _read(monkeypatch, log_on=log_on, admin=admin, rows=rows)
    assert fake.calls == 1
    _, fake = await _read(monkeypatch, log_on=log_on, admin=False, rows=rows, subject="")
    assert fake.calls == 0


async def test_a_role_check_that_raises_answers_no_reason(monkeypatch):
    """With the log off the role check still runs first: a check that cannot answer
    raises, and `log_off` is not returned in its place."""
    from server.auth import authz

    fake = _FakeCH([])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    monkeypatch.setattr(settings, "search_trace_log_enabled", False)

    async def _unreadable(*_args, **_kwargs):
        raise RuntimeError("grants unreadable")

    monkeypatch.setattr(authz, "row_in_scope", _unreadable)
    with pytest.raises(RuntimeError, match="grants unreadable"):
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert fake.calls == 0
