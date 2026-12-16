"""A mentor profile holds counts, flags, hint codes and names from the server's
configuration, and no memory key or part of one.

`coordination_loop` and `records_for_identities` say how often one key was written or
read in a session and how many numbered writes share one prefix. A response's hint, the
`mentor` section of `context.pack` and the MCP handshake line tell those sentences as
they are. `mentor.brief` names the key and the prefix in a hint's `evidence`, from the
request ledger at each brief, and the hot-key read leaves out a key a user erasure
scrubbed.

The first cases run against the fake store of `tests.unit.test_mentor`; the last two run
the statements on clickhouse-local and skip without the binary."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import tests.unit.test_mentor as tm
from server.core import ttl_cache
from server.erasure.domain.scopes import ERASED
from server.erasure.store.steps_memory import EVENTS_SCRUB_MUTATION
from server.insights.api.models_mentor import MentorBriefInput, MentorBriefOutput
from server.insights.app import mentor as m
from server.insights.app import mentor_brief as handler
from server.insights.app import mentor_rules
from server.memory.api.models_context import ContextPackInput
from server.memory.app import context_pack
from server.observability import degradations
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run

_LEASE, _POINTER, _PREFIX = "visa/lease", "visa/pointer", "visa-claim"
# The two hints that are about one key or one key prefix.
_KEYED = {"coordination_loop", "records_for_identities"}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    m.reset_cache()
    monkeypatch.setattr(settings, "mentor_ttl_seconds", 3600, raising=False)
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 6, raising=False)
    yield
    m.reset_cache()


def _ledger(**facts: Any) -> dict[str, Any]:
    """A fake store whose ledger holds, in one session, 12 sets of one key and 40 gets of
    another whose value is 20 characters, and 40 numbered writes, 30 under one prefix."""
    held = {
        "max_sets_one_key": 12,
        "hot_set_key": _LEASE,
        "max_gets_one_key": 40,
        "hot_get_key": _POINTER,
        "hot_key_chars": 20,
        "id_keyed_sets": 40,
        "top_prefix_sets": 30,
        "top_prefix": _PREFIX,
    }
    usage = tm._usage(memory__set=300, memory__get=300, memory__search=300)
    return tm._store(usage, 30, **{**held, **facts})


def _wired(
    monkeypatch: pytest.MonkeyPatch, store: dict[str, Any] | None = None, *, repos: int = 0
) -> tm._CH:
    """One fake store behind the profile read and the reads `mentor.brief` makes."""
    answers = {
        **tm._EVIDENCE_ROWS,
        tm.M_RETENTION: [{"retention_days": 0}],
        **(_ledger() if store is None else store),
    }
    ch = tm._wire(monkeypatch, answers, repos=repos)
    monkeypatch.setattr(handler, "get_client", lambda: ch)
    return ch


def _named(text: str, names: tuple[str, ...] = (_LEASE, _POINTER, _PREFIX)) -> list[str]:
    return [name for name in names if name in text]


# --- what each outlet tells, taken once: a profile hint said to an agent is not said again


def _calls(agent: str = "a") -> str:
    """The hints eight calls of eight sessions are told."""
    told = [
        m.call_hint(
            "memory.list",
            {},
            {"items": []},
            session_key=f"session-{n}",
            org="o",
            namespace="ns",
            agent=agent,
        )
        for n in range(8)
    ]
    return " | ".join(f"{hint[0]}: {hint[1]}" for hint in told if hint)


def _pack(agent: str = "a") -> str:
    """The `mentor` section of a startup pack."""
    put: dict[str, str] = {}

    def _put(name: str, body: str, **_meta: Any) -> None:
        put[name] = body

    asked = ContextPackInput(org="o", namespace="ns", agent=agent, mode="startup")
    asyncio.run(context_pack._advisory_mentor(asked, lambda _name: True, _put))
    return put.get("mentor", "")


def _handshake(agent: str = "a") -> str:
    return m.top_hint_line("o", "ns", agent)


_OUTLETS: dict[str, Callable[..., str]] = {
    "calls": _calls,
    "pack": _pack,
    "handshake": _handshake,
}


def _brief(agent: str = "a", **asked: Any) -> MentorBriefOutput:
    return asyncio.run(
        handler.handle_mentor_brief(MentorBriefInput(org="o", namespace="ns", agent=agent, **asked))
    )


def _evidence(out: MentorBriefOutput, code: str) -> dict[str, Any]:
    (hint,) = [h for h in out.hints if h.code == code]
    return hint.evidence


def _sent(ch: tm._CH, marker: str) -> list[dict[str, Any]]:
    """The parameters of each statement sent that holds `marker`, in order."""
    return [params for sql, params in zip(ch.sqls, ch.params, strict=True) if marker in sql]


# --- the profile and the hints nobody asked for ------------------------------------------


def test_a_profile_keeps_no_memory_key_or_key_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    _wired(monkeypatch)
    profile = tm._profile()
    assert tm._codes(profile) >= _KEYED
    assert _named(repr(profile)) == []


@pytest.mark.parametrize("outlet", sorted(_OUTLETS))
def test_no_unasked_hint_names_a_memory_key_or_key_prefix(
    monkeypatch: pytest.MonkeyPatch, outlet: str
) -> None:
    _wired(monkeypatch)
    assert tm._profile() is not None
    told = _OUTLETS[outlet]()
    assert "coordination_loop" in told, told
    assert _named(told) == [], told


def test_every_profile_fact_is_a_number_a_flag_or_a_named_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fact a later read keeps as text fails here, also when the fake answers it empty."""
    # Hint codes, and names from the server's configuration.
    named_lists = ("shown_codes", "tracker_sources", "repo_names")
    _wired(monkeypatch, repos=2)
    profile = tm._profile()
    assert profile is not None and "coordination_loop" in tm._codes(profile)
    facts = dict(profile.facts)
    lists = [facts.pop(name) for name in named_lists]
    assert all(isinstance(held, list) for held in lists), lists
    assert {k: v for k, v in facts.items() if not isinstance(v, int | float)} == {}
    evidence = {(h.code, k): v for h in profile.hints for k, v in h.evidence.items()}
    assert {k: v for k, v in evidence.items() if not isinstance(v, int | float)} == {}


# --- mentor.brief reads the names at each brief -----------------------------------------


@pytest.mark.parametrize("window", [m.WINDOW_SECONDS_DEFAULT, 3600], ids=["week", "hour"])
def test_the_brief_names_the_key_and_the_prefix_from_its_own_read(
    monkeypatch: pytest.MonkeyPatch, window: int
) -> None:
    ch = _wired(monkeypatch)
    out = _brief(window_seconds=window)
    assert _evidence(out, "coordination_loop")["key"] == _LEASE
    records = _evidence(out, "records_for_identities")
    assert (records["top_prefix"], records["top_prefix_sets"]) == (_PREFIX, 30)
    assert _named(" ".join(h.text for h in out.hints)) == []
    # The brief sends each of the two statements once more, over the profile's scope and
    # window.
    scope = {"org": "o", "ns": "ns", "agent": "a", "win": window}
    for marker in (tm.M_HOT, tm.M_PREFIX):
        profile_read, brief_read = _sent(ch, marker)
        assert {k: profile_read[k] for k in scope} == scope
        assert {k: brief_read[k] for k in scope} == scope
    # The hint fired on writes, so the brief reads no value's length.
    assert len(_sent(ch, tm.M_HOTCHARS)) == 1
    # A hint the profile does not hold costs the brief no read.
    m.reset_cache()
    quiet = _wired(monkeypatch, tm._store(tm._usage(memory__set=10), 3))
    assert not (_KEYED & {h.code for h in _brief().hints})
    assert (len(_sent(quiet, tm.M_HOT)), len(_sent(quiet, tm.M_PREFIX))) == (1, 1)


def test_the_brief_names_no_key_the_ledger_no_longer_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _wired(monkeypatch)
    assert tm._codes(tm._profile()) >= _KEYED
    ch.by_marker[tm.M_HOT] = []
    ch.by_marker[tm.M_PREFIX] = []
    out = _brief()  # the profile is still cached
    assert {h.code for h in out.hints} >= _KEYED
    assert _named(out.model_dump_json()) == []


@pytest.mark.parametrize(
    ("sets", "sets_at_brief", "gets_at_brief"),
    [
        (12, mentor_rules.HOT_SET_PER_SESSION - 1, 40),
        (3, 3, mentor_rules.HOT_GET_PER_SESSION - 1),
    ],
    ids=["writes", "reads"],
)
def test_the_brief_names_no_key_or_prefix_under_the_rules_count(
    monkeypatch: pytest.MonkeyPatch, sets: int, sets_at_brief: int, gets_at_brief: int
) -> None:
    """The hint fired on its writes, or with 3 sets of one key on its 40 reads alone."""
    ch = _wired(monkeypatch, _ledger(max_sets_one_key=sets))
    assert tm._codes(tm._profile()) >= _KEYED
    # The ledger still holds the key and the prefix, each one under its rule's count.
    ch.by_marker[tm.M_HOT] = [
        {
            "max_sets_one_key": sets_at_brief,
            "max_gets_one_key": gets_at_brief,
            "hot_set_key": _LEASE,
            "hot_get_key": _POINTER,
        }
    ]
    ch.by_marker[tm.M_PREFIX] = [
        {"top_prefix_sets": mentor_rules.RECORDS_MIN_SAME_PREFIX - 1, "top_prefix": _PREFIX}
    ]
    out = _brief()  # the profile is still cached
    assert {h.code for h in out.hints} >= _KEYED
    assert _named(out.model_dump_json()) == []


def test_the_brief_names_the_read_key_when_the_hint_fired_on_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wired(monkeypatch, _ledger(max_sets_one_key=3))
    assert _evidence(_brief(), "coordination_loop")["key"] == _POINTER


@pytest.mark.parametrize(("chars", "named"), [(5000, False), (20, True)], ids=["long", "short"])
def test_the_brief_names_a_read_key_only_while_its_live_value_is_short(
    monkeypatch: pytest.MonkeyPatch, chars: int, named: bool
) -> None:
    """The rule counts a read key only while its live value is short; the brief names one
    under the same condition, from a length it reads for that key."""
    ch = _wired(monkeypatch, _ledger(max_sets_one_key=3))
    profile = tm._profile()
    assert profile is not None
    loop = profile.hint("coordination_loop")
    assert loop is not None and loop.text.startswith("one key was read 40× in one session: ")
    # Another key is the most read one at the brief.
    claim = "visa-claim/1041"
    ch.by_marker[tm.M_HOT] = [
        {"max_sets_one_key": 3, "max_gets_one_key": 60, "hot_set_key": _LEASE, "hot_get_key": claim}
    ]
    ch.by_marker[tm.M_HOTCHARS] = [{"hot_key_chars": chars}]
    evidence = _evidence(_brief(), "coordination_loop")
    assert evidence.get("key") == (claim if named else None)
    # The length is read for that key alone, over the profile's scope.
    profile_read, brief_read = _sent(ch, tm.M_HOTCHARS)
    assert (profile_read["hot_key"], brief_read["hot_key"]) == (_POINTER, claim)
    assert (brief_read["org"], brief_read["ns"]) == ("o", "ns")


def test_the_brief_names_no_key_of_the_side_the_hint_did_not_fire_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A value of 5,000 characters read in a loop is no coordination state: the hint fires
    # on the writes alone.
    ch = _wired(monkeypatch, _ledger(hot_key_chars=5000))
    profile = tm._profile()
    assert profile is not None
    loop = profile.hint("coordination_loop")
    assert loop is not None and loop.text.startswith("one key was written 12× in one session: ")
    # The written key's rows leave the ledger; the read key's stay.
    ch.by_marker[tm.M_HOT] = [
        {"max_sets_one_key": 0, "max_gets_one_key": 40, "hot_set_key": "", "hot_get_key": _POINTER}
    ]
    assert "key" not in _evidence(_brief(), "coordination_loop")


def test_a_failed_key_read_is_noted_and_names_none(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _wired(monkeypatch)
    assert tm._codes(tm._profile()) >= _KEYED
    ch.by_marker[tm.M_HOT] = RuntimeError("down")
    degradations.begin()
    out = _brief()
    assert degradations.current() == ["mentor.brief: keys_unread (RuntimeError)"]
    assert {h.code for h in out.hints} >= _KEYED
    assert _named(out.model_dump_json()) == []
    # The prefix is not read after the hot-key read failed.
    assert len(_sent(ch, tm.M_PREFIX)) == 1


@pytest.mark.parametrize("marker", [tm.M_HOTCHARS, tm.M_PREFIX], ids=["length", "prefix"])
def test_a_read_that_fails_after_the_hot_key_read_found_a_key_names_none(
    monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    # The hint fired on reads, so the brief reads the read key's length, then the prefix.
    ch = _wired(monkeypatch, _ledger(max_sets_one_key=3))
    assert tm._codes(tm._profile()) >= _KEYED
    ch.by_marker[marker] = RuntimeError("down")
    degradations.begin()
    out = _brief()
    assert degradations.current() == ["mentor.brief: keys_unread (RuntimeError)"]
    assert {h.code for h in out.hints} >= _KEYED
    assert _named(out.model_dump_json()) == []
    assert len(_sent(ch, tm.M_HOT)) == 2


# --- the statements, on clickhouse-local -------------------------------------------------


def _inserted(agent: str, calls: list[tuple[str, str, str, str]]) -> str:
    """One insert of `agent`'s calls into the ledger, each (user, session, operation,
    memory key)."""
    values = ", ".join(
        f"('o', 'ns', '{agent}', '{user}', '{session}', '{operation}', '{key}', 'request', 1, "
        "generateUUIDv4(), now())"
        for user, session, operation, key in calls
    )
    return (
        "INSERT INTO loom.agent_events (org, namespace, agent, user_id, session_id, operation, "
        f"memory_key, kind, success, request_id, ts) VALUES {values}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_hot_key_read_leaves_out_a_key_an_erasure_scrubbed() -> None:
    """Thirty scrubbed keys of one session are not one key written thirty times."""
    calls = [
        *[(ERASED, "session-b", "memory.set", ERASED)] * 30,
        ("user-a", "session-a", "memory.set", "user-a/note"),
    ]
    reads = tm._ledger_reads([_inserted("claude-code", calls)], sets=mentor_rules.SETS)
    hot = asyncio.run(reads.hot_keys())
    assert (hot["max_sets_one_key"], hot["hot_set_key"]) == (1, "user-a/note")


def _scrub_user(ch: KeptCH, user: str) -> None:
    """The user erasure's statement on the ledger's two tables, from its own constant."""
    for table in ("loom.agent_events", "loom.agent_events_private"):
        asyncio.run(
            ch.execute(
                f"ALTER TABLE {table} {EVENTS_SCRUB_MUTATION}, "
                f"subject = if(subject = {{p:String}}, '{ERASED}', subject) "
                "WHERE org = {org:String} AND (user_id = {uid:String} OR subject = {p:String}) "
                "SETTINGS mutations_sync = 2",
                {"org": "o", "uid": user, "p": f"user:{user}"},
            )
        )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_no_outlet_names_a_key_once_its_ledger_rows_are_scrubbed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One profile lifetime over real statements: the profile is read, a user erasure
    scrubs the ledger, and every outlet is asked while the profile is still cached."""
    lease, prefix = "user-b/visa-appointment/lease", "user-b-claim"
    ch = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    calls = [
        *[("user-b", "session-b", "memory.set", lease)] * 12,
        *[("user-b", "session-b2", "memory.set", f"{prefix}-{n}") for n in range(1001, 1031)],
        ("user-a", "session-a", "memory.set", "user-a/note"),
        *[("user-a", "session-a", "memory.search", "")] * 2,
    ]
    run([_inserted("bot", calls)], "SELECT 1", path=tmp_path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(handler, "get_client", lambda: ch)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", list)
    monkeypatch.setattr("server.tracker.domain.sources.endpoints", dict)

    async def _no_backlog(*_a: Any, **_k: Any) -> dict[str, dict[str, int]]:
        return {}

    monkeypatch.setattr(handler, "_conflict_backlog", _no_backlog)
    # A clock that moves only when the case moves it.
    clock = [1000.0]
    frozen = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(ttl_cache, "time", frozen)
    monkeypatch.setattr(m, "time", frozen)

    profile = asyncio.run(m.mentor_profile("o", "ns", "bot"))
    assert tm._codes(profile) >= _KEYED
    # While the ledger holds them, the brief names the key and the prefix.
    before = _brief("bot")
    assert _evidence(before, "coordination_loop")["key"] == lease
    assert _evidence(before, "records_for_identities")["top_prefix"] == prefix

    _scrub_user(ch, "user-b")
    clock[0] += settings.mentor_ttl_seconds - 1
    assert m.cached_profile("o", "ns", "bot") is profile
    told = {name: outlet("bot") for name, outlet in _OUTLETS.items()}
    told["brief"] = _brief("bot").model_dump_json()
    # The key the ledger now holds most was written once, under the rule's count: the
    # brief does not name it as the key the hint is about.
    for outlet, text in told.items():
        assert "coordination_loop" in text, outlet
        assert _named(text, (lease, prefix, ERASED, "user-a/note")) == [], (outlet, text)

    clock[0] += 2
    again = asyncio.run(m.mentor_profile("o", "ns", "bot"))
    assert again is not None and again is not profile
    assert again.facts["max_sets_one_key"] == 1 and not (_KEYED & tm._codes(again))
