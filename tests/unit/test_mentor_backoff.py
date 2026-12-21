"""A profile hint shown in many sessions and followed in none is muted at delivery: the call
hint, the `context.pack` section and the handshake line skip it, `mentor.brief` still lists
it. Runs the profile compute against a fake store: no ClickHouse."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from server.insights.app import mentor as m
from server.insights.app import mentor_brief as brief
from server.insights.app import mentor_rules
from server.settings import settings
from tests.unit.mentor_seed import seed_profile
from tests.unit.test_mentor import gate_lists

CODE = "code_index_unused"
# The `code.*` calls made in the caller's readable code namespaces: none here.
M_CODE_CALLS = "startsWith(operation, 'code.')"
M_USAGE = "GROUP BY operation ORDER BY n DESC LIMIT 400"
M_SESS = "uniqExact(session_id) AS sessions"
M_SHOWN = "min(ts) AS first_ts"
M_LATER = "max(ts) AS last_ts"


class _CH:
    """Answers `query_all` / `query_one` by the first marker found in the SQL."""

    def __init__(self, by_marker: dict[str, Any]) -> None:
        self.by_marker = by_marker
        self.sqls: list[str] = []
        self.params: list[dict[str, Any]] = []

    def _answer(self, sql: str, params: dict[str, Any] | None) -> Any:
        self.sqls.append(sql)
        self.params.append(params or {})
        for marker, rows in self.by_marker.items():
            if marker in sql:
                return rows
        return None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return list(self._answer(sql, params) or [])

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = self._answer(sql, params)
        return (rows[0] if rows else None) if isinstance(rows, list) else rows


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch):
    m.reset_cache()
    monkeypatch.setattr(settings, "mentor_ttl_seconds", 3600, raising=False)
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 6, raising=False)
    yield
    m.reset_cache()


def _wire(monkeypatch: pytest.MonkeyPatch, *, shown: int, followed: tuple[str, ...] = ()) -> _CH:
    """A namespace with one readable code repository and a quiet agent: `code_index_unused`
    fires. `shown` sessions were told it; `followed` names the sessions that called a hinted
    op afterwards."""
    ch = _CH(
        {
            # First: the code-call read ends as the usage read does.
            M_CODE_CALLS: [],
            M_USAGE: [{"operation": "memory.set", "n": 1159}],
            M_SESS: [{"sessions": 43}],
            M_SHOWN: [
                {"session_id": f"s{i}", "code": CODE, "first_ts": 10 + i} for i in range(shown)
            ],
            M_LATER: [
                {"session_id": sid, "operation": "code.search", "last_ts": 99} for sid in followed
            ],
        }
    )
    import server.core.ch as _ch
    from server.code.domain.index import repos as _repos
    from server.tracker.domain import sources as _sources

    monkeypatch.setattr(_ch, "get_client", lambda: ch)
    monkeypatch.setattr(
        _repos,
        "configured_repos",
        lambda: [SimpleNamespace(org="o", namespace="code-0", repo="acme/r0", org_readable=True)],
    )
    gate_lists(monkeypatch)
    monkeypatch.setattr(_sources, "endpoints", dict)
    return ch


def _profile() -> mentor_rules.MentorProfile:
    """The computed profile; the cache then holds a copy with `CODE` as its only hint, so
    what reaches the agent is this hint or nothing."""
    p = asyncio.run(m.mentor_profile("o", "ns", "a", auth=None))
    assert p is not None and p.hint(CODE) is not None
    only = dataclasses.replace(p, hints=(p.hint(CODE),))
    seed_profile(("o", "ns", "a"), 10**12, only)
    return p


def _call_hint() -> tuple[str, str] | None:
    return m.call_hint(
        "memory.list",
        {},
        {"items": []},
        session_key="fresh-session",
        org="o",
        namespace="ns",
        agent="a",
    )


def _pack_and_line() -> tuple[str, str]:
    p = m.cached_profile("o", "ns", "a", auth=None)
    return m.pack_section(p)[0], m.top_hint_line("o", "ns", "a", auth=None)


def test_a_hint_shown_in_five_sessions_and_followed_in_none_is_muted_where_it_is_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, shown=m.MUTE_AFTER_SESSIONS)
    p = _profile()
    assert p.facts["muted_codes"] == [CODE]
    # Not the call hint, not the pack section, not the handshake line; the profile keeps it.
    assert _call_hint() is None
    assert _pack_and_line() == ("", "")
    assert p.hint(CODE) is not None


def test_a_hint_followed_once_is_not_muted(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, shown=m.MUTE_AFTER_SESSIONS, followed=("s2",))
    p = _profile()
    assert not p.facts.get("muted_codes")
    pack, line = _pack_and_line()
    assert CODE in pack and CODE in line
    hint = _call_hint()
    assert hint is not None and hint[0] == CODE


def test_a_hint_shown_in_fewer_sessions_than_the_limit_is_not_muted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, shown=m.MUTE_AFTER_SESSIONS - 1)
    p = _profile()
    assert not p.facts.get("muted_codes")
    pack, line = _pack_and_line()
    assert CODE in pack and CODE in line
    hint = _call_hint()
    assert hint is not None and hint[0] == CODE


def test_the_brief_still_lists_a_muted_hint_and_its_adoption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.insights.api.models_mentor import MentorBriefInput

    ch = _wire(monkeypatch, shown=m.MUTE_AFTER_SESSIONS)
    p = _profile()
    assert p.facts["muted_codes"] == [CODE]

    async def _p(*_a: Any, **_k: Any) -> Any:
        return p

    async def _backlog(*_a: Any, **_k: Any) -> dict[str, dict[str, int]]:
        return {}

    monkeypatch.setattr(m, "mentor_profile", _p)
    monkeypatch.setattr("server.memory.app.conflicts_ops.conflict_backlog", _backlog)
    monkeypatch.setattr(brief, "get_client", lambda: ch)
    out = asyncio.run(
        brief.handle_mentor_brief(MentorBriefInput(org="o", namespace="ns", agent="a"))
    )
    assert CODE in {h.code for h in out.hints}
    adoption = {a.code: (a.shown_sessions, a.followed_sessions) for a in out.adoption}
    assert adoption[CODE] == (m.MUTE_AFTER_SESSIONS, 0)


def test_the_adoption_reads_are_scoped_to_the_agent_and_window_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _wire(monkeypatch, shown=m.MUTE_AFTER_SESSIONS)
    _profile()
    for marker in (M_SHOWN, M_LATER):
        i = next(i for i, s in enumerate(ch.sqls) if marker in s)
        sql, params = ch.sqls[i], ch.params[i]
        assert "org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}" in sql
        assert "ts >= now() - INTERVAL {win:UInt32} SECOND" in sql
        assert (params["org"], params["ns"], params["agent"]) == ("o", "ns", "a")
        assert params["win"] == m.WINDOW_SECONDS_DEFAULT
    shown_i = next(i for i, s in enumerate(ch.sqls) if M_SHOWN in s)
    assert "LIMIT {cap:UInt32}" in ch.sqls[shown_i]
    assert ch.params[shown_i]["cap"] == brief.ADOPTION_ROW_CAP
    # The follow-up read asks about the shown sessions only.
    later_i = next(i for i, s in enumerate(ch.sqls) if M_LATER in s)
    assert ch.params[later_i]["sessions"] == [f"s{i}" for i in range(m.MUTE_AFTER_SESSIONS)]


def test_a_failed_adoption_read_mutes_nothing_and_is_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, shown=m.MUTE_AFTER_SESSIONS)

    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(m.mentor_store, "hints_shown", _boom)
    p = _profile()
    assert not p.facts.get("muted_codes") and "muted_hints: RuntimeError" in p.skipped


def _four_hints(muted: tuple[str, ...]) -> mentor_rules.MentorProfile:
    hints = tuple(
        mentor_rules.Hint(code=c, severity="info", text=f"text of {c}", ops=()) for c in "abcd"
    )
    return mentor_rules.MentorProfile(
        org="o",
        namespace="ns",
        agent="a",
        window_seconds=1,
        usage={},
        sessions=9,
        facts={"muted_codes": list(muted)},
        hints=hints,
    )


def _pack_mentor(
    monkeypatch: pytest.MonkeyPatch, profile: mentor_rules.MentorProfile
) -> tuple[str, dict[str, Any]]:
    """The body and the meta the pack's mentor producer puts for `profile`."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app import context_pack

    put: dict[str, tuple[str, dict[str, Any]]] = {}

    async def _read(*_identity: str, **_k: Any) -> mentor_rules.MentorProfile:
        return profile

    def _put(name: str, body: str, **meta: Any) -> None:
        put[name] = (body, meta)

    monkeypatch.setattr(m, "mentor_profile", _read)
    asked = ContextPackInput(org="o", namespace="ns", agent="a")
    asyncio.run(context_pack._advisory_mentor(asked, lambda _name: True, _put))
    return put["mentor"]


def test_the_pack_reports_as_shown_the_hints_its_section_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A muted hint leaves the section, and the next hint takes its place: the meta names
    the hints the section holds, not the profile's first ones."""
    body, meta = _pack_mentor(monkeypatch, _four_hints(muted=("a",)))
    assert [c for c in "abcd" if f"{c}: text of {c}" in body] == ["b", "c", "d"]
    assert meta["extra_meta"]["shown"] == ["b", "c", "d"]
    assert meta["extra_meta"]["codes"] == ["a", "b", "c", "d"]


def test_the_pack_does_not_report_a_hint_the_character_cap_cut() -> None:
    profile = _four_hints(muted=("a",))
    whole, _ = m.pack_section(profile)
    body, shown = m.pack_section(profile, cap=len(whole) - 1)
    assert shown == ["b", "c"] and "d: text of d" not in body


def test_the_pack_reports_as_shown_the_hints_the_callers_mentor_budget_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's mentor budget below the renderer's cap: a hint the budget has no room
    for leaves the section whole, and the meta names the hints the final section holds."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app import context_pack

    texts = {"a": "x" * 150, "b": "y" * 150, "c": "z" * 50}
    profile = dataclasses.replace(
        _four_hints(muted=()),
        hints=tuple(
            mentor_rules.Hint(code=c, severity="info", text=t, ops=()) for c, t in texts.items()
        ),
    )

    async def _read(*_identity: str, **_k: Any) -> mentor_rules.MentorProfile:
        return profile

    monkeypatch.setattr(m, "mentor_profile", _read)
    asked = ContextPackInput(
        org="o", namespace="ns", agent="a", section_token_budgets={"mentor": 80}
    )
    st = context_pack._PackState(asked, {})
    asyncio.run(context_pack._advisory_mentor(asked, lambda _name: True, st.put))
    section, meta = st.sections["mentor"], st.section_meta["mentor"]
    # The three hints need more than the 320 characters the budget gives the section.
    assert len(m.pack_section(profile)[0]) > meta["tokens_budget"] * 4 == 320
    assert [c for c in texts if f"{c}: {texts[c]}" in section] == ["a"]
    assert meta["shown"] == ["a"] and meta["codes"] == ["a", "b", "c"]
    assert not meta["truncated"] and section.endswith("mentor.brief has the evidence")
