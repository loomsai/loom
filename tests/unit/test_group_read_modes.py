"""`code.search`, and `code.grep` and `code.symbol` in presence mode, given `repo_group`.

A group stands for its indexed members, every one of which the caller must read
(`groups.authorize`): the members run as a `namespaces` list does, up to 16 of them,
`code_search_fanout_max_namespaces` at once under the one fan-out deadline. The mode
rules are the handlers': `repo_group` with `namespaces` is refused, grep and symbol take
it in presence mode only, and a `namespace` the request names must be a member, checked
only once the caller is known to read the group.

The group store is an in-memory list and the directory gate a table per caller: a
namespace the caller holds is readable, one in `REQUEST_ONLY` is listed for the caller
to request, any other is hidden. The single-namespace op is a fake that records what it
was asked, how many ran at once and how the reads it sends would be sent.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.code.api.models_grep import CodeGrepInput, CodeGrepOutput
from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.api.models_symbol import CodeSymbolInput, CodeSymbolOutput
from server.code.app import grep as grep_mod
from server.code.app import groups, repos, result_lessons
from server.code.app import presence as cp
from server.code.app import search_fanout as fo
from server.code.app.search import handler as h
from server.code.app.symbol import symbol as hy
from server.code.domain import deadline as code_deadline
from server.code.domain.repo_groups import GroupRecord
from server.code.domain.scope import (
    apply_code_scope,
    current_code_scope,
    reset_code_scope,
    set_code_scope,
)
from server.code.domain.units import CodeUnit
from server.code.store import repo_groups as store
from server.core import ch as ch_mod
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.principals import ORG, acting_as, principal

MEMBERS = tuple(f"code-svc-{i:02d}" for i in range(16))
REQUEST_ONLY = {"code-pending"}
READER = principal("viewer", subject="reader", namespaces=(*MEMBERS, "code-other"))
PARTIAL = principal("viewer", subject="partial", namespaces=MEMBERS[:2])


def _group(name: str, *members: str) -> GroupRecord:
    at = datetime(2026, 1, 1)
    return GroupRecord(
        org=ORG,
        repo_group=name,
        members=members,
        description="",
        created_at=at,
        updated_at=at,
        is_deleted=False,
        version=1,
    )


GROUPS = (
    _group("checkout", *MEMBERS[:3]),
    _group("everything", *MEMBERS),
    _group("mixed", MEMBERS[0], "code-pending", "code-secret"),
    _group("one-left", MEMBERS[0], "code-retired"),
)


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org's groups, every namespace above but `code-retired` indexed, and the gate."""
    indexed = {*MEMBERS, "code-other", "code-pending", "code-secret"}

    async def groups_of_org(org: str, *, fresh: bool = False, ch: Any = None) -> list[GroupRecord]:
        return list(GROUPS) if org == ORG else []

    async def listing_gates(
        auth: Any, org: str, namespaces: Collection[str] | None = None
    ) -> dict[str, bool | None]:
        asked = indexed if namespaces is None else namespaces
        return {
            ns: True
            if auth is None or ns in auth.namespaces
            else (False if ns in REQUEST_ONLY else None)
            for ns in asked
            if ns in indexed
        }

    async def scope_refusal(
        message: str, required_role: Any, org: str, *namespaces: str
    ) -> AuthInsufficientError:
        return AuthInsufficientError(message)

    monkeypatch.setattr(store, "groups_of_org", groups_of_org)
    monkeypatch.setattr(repos, "listing_gates", listing_gates)
    monkeypatch.setattr(groups, "scope_refusal", scope_refusal)


@pytest.fixture
def as_of(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every namespace has an index behind it, so an empty answer reads `absent`."""

    async def index_as_of(repo: Any, org: str, ns: str) -> dict[str, Any]:
        return {"commit": f"{ns}-head", "status": "fresh"}

    monkeypatch.setattr("server.code.app.common.index_as_of", index_as_of)


class _Single:
    """The single-namespace op: an answer per namespace after `delays` seconds (0.01 by
    default), recording each input, the most that ran at once, and each read's
    `readonly` setting as the ClickHouse client would send it."""

    def __init__(self, answer: Any, delays: dict[str, float] | None = None) -> None:
        self.answer = answer
        self.delays = delays or {}
        self.calls: list[Any] = []
        self.running = 0
        self.most = 0
        self.readonly: list[Any] = []

    async def __call__(self, inp: Any) -> Any:
        self.calls.append(inp)
        self.readonly.append(ch_mod.statement_settings("SELECT 1").get("readonly"))
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await asyncio.sleep(self.delay(inp))
        finally:
            self.running -= 1
        return self.answer(inp.namespace)

    def delay(self, inp: Any) -> float:
        return self.delays.get(inp.namespace, 0.01)


class _InsideItsBudget(_Single):
    """A single op that answers at 80% of its own `deadline_ms`, read as the handlers read
    it: under 200 ms reads as 200."""

    def delay(self, inp: Any) -> float:
        return 0.8 * max(code_deadline.MIN_MS, inp.deadline_ms) / 1000


def _search_answer(ns: str) -> CodeSearchOutput:
    unit = CodeUnit(
        unit_id=f"{ns}-c1", path=f"src/{ns}.py", start_line=1, end_line=9, symbol="f", body="x"
    )
    return CodeSearchOutput(
        results=[unit],
        route="hybrid",
        retrieval_risk="low",
        as_of={"commit": f"{ns}-head"},
        trace_run_id=f"run-{ns}",
    )


def _symbol_answer(ns: str) -> CodeSymbolOutput:
    unit = CodeUnit(unit_id=f"{ns}-s", path=f"src/{ns}.py", start_line=3, end_line=9, symbol="f")
    return CodeSymbolOutput(definitions=[unit], trace_run_id=f"run-{ns}")


def _grep_answer(ns: str) -> CodeGrepOutput:
    return CodeGrepOutput(
        matches=[],
        files=[{"path": f"src/{ns}.py", "chunks": 1, "first_line": 4}],
        files_total=1,
        chunks_matched=1,
    )


def _search(**kw: Any) -> CodeSearchInput:
    return CodeSearchInput(query="how are orders priced", org=ORG, **kw)


def _symbol(**kw: Any) -> CodeSymbolInput:
    return CodeSymbolInput(name="price_order", org=ORG, **kw)


def _grep(**kw: Any) -> CodeGrepInput:
    return CodeGrepInput(pattern="price_order", org=ORG, **kw)


@contextmanager
def _code_scope(namespace: str) -> Iterator[None]:
    """The MCP connection's code scope (`X-Loom-Code-Scope`) names `namespace` of ORG."""
    token = set_code_scope(f"{ORG}/{namespace}")
    try:
        yield
    finally:
        reset_code_scope(token)


def _search_over_mcp(**arguments: Any) -> CodeSearchInput:
    """A code.search as `tools/call` validates it: the connection's code scope fills an
    absent namespace, and the org with it, before validation."""
    arguments = {"query": "how are orders priced", **arguments}
    apply_code_scope("code.search", arguments, current_code_scope())
    return CodeSearchInput.model_validate(arguments)


def _fanned(monkeypatch: pytest.MonkeyPatch, single: _Single) -> list[dict[str, Any]]:
    """Route the search handler's fan-out to `single`; each call's namespaces and group."""
    real, seen = fo.fan_out, []

    async def fan_out(inp: CodeSearchInput, _single: Any, *, group: str = "") -> CodeSearchOutput:
        seen.append({"namespaces": list(inp.namespaces), "group": group, "inp": inp})
        return await real(inp, single, group=group)

    monkeypatch.setattr(fo, "fan_out", fan_out)
    return seen


async def _with_shape(coro: Any) -> tuple[Any, str]:
    """The answer, and the budget shape the request noted."""
    note_budget_shape("")
    out = await coro
    return out, current_budget_shape()


# ---- mode rules ----------------------------------------------------------------


async def test_repo_group_and_namespaces_are_exclusive() -> None:
    with pytest.raises(ValidationError, match="code.search: repo_group and namespaces are"):
        await h.handle_code_search(_search(repo_group="checkout", namespaces=MEMBERS[:2]))
    with pytest.raises(ValidationError, match="code.grep: repo_group and namespaces are"):
        await grep_mod.handle_code_grep(
            _grep(mode="presence", repo_group="checkout", namespaces=list(MEMBERS[:2]))
        )


async def test_grep_takes_a_group_in_presence_mode_only() -> None:
    with pytest.raises(ValidationError) as e:
        await grep_mod.handle_code_grep(_grep(mode="matches", repo_group="checkout"))
    assert str(e.value.message) == (
        "code.grep: repo_group works in mode 'presence' (which repositories contain the "
        "pattern); for lines, call code.grep with namespace set to one member"
    )
    with pytest.raises(ValidationError, match="mode 'presence'"):
        await grep_mod.handle_code_grep(_grep(mode="files", repo_group="checkout"))


async def test_symbol_takes_a_group_with_presence_only() -> None:
    with pytest.raises(ValidationError) as e:
        await hy.handle_code_symbol(_symbol(repo_group="checkout"))
    assert str(e.value.message) == (
        "code.symbol: repo_group works with presence: true (which repositories define it); "
        "for the definition, call code.symbol with namespace set to one member"
    )


async def test_an_unknown_group_and_one_the_caller_reads_none_of_answer_alike() -> None:
    lonely = principal("viewer", subject="lonely", namespaces=("code-other",))
    with acting_as(lonely):
        for name in ("nope", "checkout"):
            with pytest.raises(NotFoundError) as e:
                await h.handle_code_search(_search(repo_group=name))
            assert str(e.value.message) == f"code.search: no repository group {name!r}"
        with pytest.raises(NotFoundError, match="code.symbol: no repository group 'checkout'"):
            await hy.handle_code_symbol(_symbol(presence=True, repo_group="checkout"))
        with pytest.raises(NotFoundError, match="code.grep: no repository group 'checkout'"):
            await grep_mod.handle_code_grep(_grep(mode="presence", repo_group="checkout"))


# ---- membership ----------------------------------------------------------------


async def test_a_namespace_outside_the_group_is_refused_once_the_group_is_read() -> None:
    with acting_as(READER):
        with pytest.raises(ValidationError) as e:
            await h.handle_code_search(_search(repo_group="checkout", namespace="code-other"))
    assert str(e.value.message) == (
        "code.search: namespace 'code-other' is not an indexed member of repository group "
        "'checkout'; pass one of its members as namespace"
    )
    # A caller who cannot read every member learns that, not who the members are.
    with acting_as(PARTIAL), pytest.raises(AuthInsufficientError) as refused:
        await h.handle_code_search(_search(repo_group="mixed", namespace="code-other"))
    assert "members you cannot read: code-pending; and 1 repository" in str(refused.value)
    assert "(namespaces=[code-svc-00] searches the members you can read)" in str(refused.value)


async def test_the_named_member_leads_and_the_transports_default_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    single = _Single(_search_answer)
    seen = _fanned(monkeypatch, single)
    with acting_as(READER):
        await h.handle_code_search(_search(repo_group="checkout", namespace=MEMBERS[2]))
        # The transport fills an absent namespace with the plane's default only after the
        # body is validated; that default names no member and leads nothing.
        filled = _search(repo_group="checkout").model_copy(update={"namespace": "code-default"})
        await h.handle_code_search(filled)
    assert seen[0]["namespaces"] == [MEMBERS[2], MEMBERS[0], MEMBERS[1]]
    assert seen[1]["namespaces"] == list(MEMBERS[:3])
    assert {s["group"] for s in seen} == {"checkout"}
    # The members run as plain single-namespace searches: no group, no list.
    assert all(c.repo_group == "" and c.namespaces == [] for c in single.calls)


async def test_the_connections_code_scope_leads_only_when_it_is_a_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    single = _Single(_search_answer)
    seen = _fanned(monkeypatch, single)
    with acting_as(READER):
        # A checkout outside the group fills `namespace` on every call; it is passed over.
        with _code_scope("code-other"):
            await h.handle_code_search(_search_over_mcp(repo_group="checkout"))
            # Named in the arguments, it is passed over the same way: the request cannot
            # tell it from the namespace the scope filled.
            await h.handle_code_search(
                _search_over_mcp(org=ORG, repo_group="checkout", namespace="code-other")
            )
            # Any other namespace the arguments name is still checked.
            with pytest.raises(ValidationError, match="'code-svc-05' is not an indexed member"):
                await h.handle_code_search(
                    _search_over_mcp(org=ORG, repo_group="checkout", namespace=MEMBERS[5])
                )
        with _code_scope(MEMBERS[2]):
            await h.handle_code_search(_search_over_mcp(repo_group="checkout"))
    assert [s["namespaces"] for s in seen] == [
        list(MEMBERS[:3]),
        list(MEMBERS[:3]),
        [MEMBERS[2], MEMBERS[0], MEMBERS[1]],
    ]


async def test_a_group_with_one_indexed_member_left_is_the_single_search_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Stop(Exception):
        pass

    def stop(org: str, ns: str) -> tuple[str, str]:
        raise _Stop((org, ns))

    monkeypatch.setattr(h, "resolve_code_identity", stop)
    with acting_as(READER), pytest.raises(_Stop) as e:
        await h.handle_code_search(_search(repo_group="one-left"))
    assert e.value.args[0] == (ORG, MEMBERS[0])


# ---- the member cap ------------------------------------------------------------


async def test_a_group_of_16_runs_while_an_explicit_list_stays_capped_at_8(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(PydanticValidationError):
        _search(namespaces=[f"n{i}" for i in range(9)])
    single = _Single(_search_answer)
    # A list of 9 that bypassed the model (a copy) is refused by the fan-out itself.
    nine = _search().model_copy(update={"namespaces": list(MEMBERS[:9])})
    with pytest.raises(ValidationError, match="9 namespaces exceed this deployment's fan-out cap"):
        await fo.fan_out(nine, single)
    assert single.calls == []
    seen = _fanned(monkeypatch, single)
    with acting_as(READER):
        out = await h.handle_code_search(_search(repo_group="everything", top_k=16))
    assert seen[0]["namespaces"] == list(MEMBERS)
    assert sorted(c.namespace for c in single.calls) == sorted(MEMBERS)
    assert out.fanout["namespaces"] == list(MEMBERS) and out.fanout["dropped"] == []


async def test_a_group_search_refuses_a_cursor() -> None:
    with acting_as(READER), pytest.raises(ValidationError, match="ONE ranked pool"):
        await h.handle_code_search(_search(repo_group="checkout", cursor="abc"))


# ---- concurrency, deadline, cut reads ------------------------------------------


async def test_a_search_never_runs_more_members_at_once_than_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 3)
    single = _Single(_search_answer)
    _fanned(monkeypatch, single)
    with acting_as(READER):
        out = await h.handle_code_search(_search(repo_group="everything"))
    assert single.most == 3 and len(single.calls) == 16
    assert out.fanout["dropped"] == []


async def test_presence_never_runs_more_members_at_once_than_the_setting(
    monkeypatch: pytest.MonkeyPatch, as_of: None
) -> None:
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 4)
    single = _Single(_symbol_answer)
    with acting_as(READER):
        out = await cp.symbol_presence(_symbol(presence=True, repo_group="everything"), single)
    assert single.most == 4 and len(single.calls) == 16
    assert out.summary["present"] == list(MEMBERS)


async def test_a_member_still_waiting_at_the_deadline_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 1)
    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 150)
    single = _Single(_search_answer, delays={MEMBERS[1]: 5.0})
    _fanned(monkeypatch, single)
    with acting_as(READER):
        out = await h.handle_code_search(_search(repo_group="checkout"))
    # The second member ran past the deadline; the third never got its turn.
    assert out.fanout["dropped"] == [MEMBERS[1], MEMBERS[2]]
    assert [c.namespace for c in single.calls] == [MEMBERS[0], MEMBERS[1]]
    assert [u.namespace for u in out.results] == [MEMBERS[0]]


async def test_a_presence_member_still_waiting_at_the_deadline_is_unknown(
    monkeypatch: pytest.MonkeyPatch, as_of: None
) -> None:
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 1)
    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 150)
    single = _Single(_grep_answer, delays={MEMBERS[1]: 5.0})
    with acting_as(READER):
        out = await cp.grep_presence(_grep(mode="presence", repo_group="checkout"), single)
    verdicts = [(r["namespace"], r["verdict"], r["reason"]) for r in out.presence]
    assert verdicts == [
        (MEMBERS[0], "present", ""),
        (MEMBERS[1], "unknown", "deadline"),
        (MEMBERS[2], "unknown", "deadline"),
    ]
    assert [c.namespace for c in single.calls] == [MEMBERS[0], MEMBERS[1]]


async def test_members_that_wait_their_turn_never_stretch_the_requests_budget(
    monkeypatch: pytest.MonkeyPatch, as_of: None
) -> None:
    # 16 members, 8 at once, 300 ms: the first wave answers at 240 ms, and the second,
    # given the 60 ms left (read as 200), is cut at 300 ms. Given the whole budget again,
    # it would answer at 480 ms.
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 8)
    search, presence = _InsideItsBudget(_search_answer), _InsideItsBudget(_grep_answer)
    _fanned(monkeypatch, search)
    with acting_as(READER):
        t0 = time.monotonic()
        out = await h.handle_code_search(_search(repo_group="everything", deadline_ms=300))
        searched = time.monotonic() - t0
        t0 = time.monotonic()
        checked = await cp.grep_presence(
            _grep(mode="presence", repo_group="everything", deadline_ms=300), presence
        )
        grepped = time.monotonic() - t0
    assert searched < 0.45 and grepped < 0.45
    assert out.fanout["dropped"] == list(MEMBERS[8:]) and out.fanout["timeout_ms"] == 300
    assert [(r["verdict"], r["reason"]) for r in checked.presence] == [
        *[("present", "")] * 8,
        *[("unknown", "deadline")] * 8,
    ]
    for single in (search, presence):
        assert all(0 < c.deadline_ms <= 300 for c in single.calls[:8])
        assert all(0 < c.deadline_ms < 100 for c in single.calls[8:])


async def test_every_member_read_is_sent_so_clickhouse_stops_it_when_cut(
    monkeypatch: pytest.MonkeyPatch, as_of: None
) -> None:
    search, presence = _Single(_search_answer), _Single(_symbol_answer)
    _fanned(monkeypatch, search)
    with acting_as(READER):
        await h.handle_code_search(_search(repo_group="checkout"))
        await cp.symbol_presence(_symbol(presence=True, repo_group="checkout"), presence)
    assert search.readonly == presence.readonly == [2, 2, 2]
    assert "readonly" not in ch_mod.statement_settings("SELECT 1")


# ---- disclosure ----------------------------------------------------------------


async def test_the_search_discloses_the_group_and_is_priced_as_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    single = _Single(_search_answer)
    _fanned(monkeypatch, single)
    stamped: list[dict[str, Any]] = []
    with (
        acting_as(READER),
        patch(
            "server.code.app.spans.set_code_span_attributes",
            side_effect=lambda **facts: stamped.append(facts),
        ),
    ):
        out, shape = await _with_shape(h.handle_code_search(_search(repo_group="checkout")))
    assert out.fanout["repo_group"] == "checkout" and shape == "group"
    assert out.model_dump()["fanout"]["repo_group"] == "checkout"
    assert stamped[-1]["group_members"] == 3 and stamped[-1]["fanout"] == 3
    # A list of namespaces is no group: no such key, the hybrid's price.
    plain, shape = await _with_shape(
        fo.fan_out(_search(namespaces=list(MEMBERS[:2])), _Single(_search_answer))
    )
    assert "repo_group" not in plain.fanout and shape == "hybrid"


async def test_presence_over_a_group_answers_per_member_and_is_priced_as_one(
    as_of: None,
) -> None:
    single = _Single(_grep_answer)
    with acting_as(READER):
        out, shape = await _with_shape(
            cp.grep_presence(_grep(mode="presence", repo_group="checkout"), single)
        )
    assert shape == "group"
    assert out.summary == {"present": list(MEMBERS[:3]), "absent": [], "unknown": []}
    assert all(c.repo_group == "" and c.mode == "files" for c in single.calls)
    # A presence check over a list keeps its own price.
    _, shape = await _with_shape(
        cp.grep_presence(_grep(mode="presence", namespaces=list(MEMBERS[:2])), single)
    )
    assert shape == ""


# ---- lessons -------------------------------------------------------------------


async def test_a_group_search_through_its_op_reads_no_lessons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No default code namespace: a lessons read scoped by the request's empty `namespace`
    # would fail, and note `enrichment_skipped`.
    monkeypatch.setattr(settings, "code_namespace", "")
    monkeypatch.setattr(settings, "code_result_lessons", True)
    single = _Single(_search_answer)
    _fanned(monkeypatch, single)
    degradations.begin()
    with acting_as(READER):
        out = await OPERATIONS_BY_NAME["code.search"].handler(_search(repo_group="checkout"))
    assert [u.namespace for u in out.results] == list(MEMBERS[:3])
    assert out.lessons == []
    assert not [note for note in degradations.current() if "enrichment_skipped" in note]
    # A group with one indexed member left searches it alone, and reads none either.
    alone = _search(repo_group="one-left")
    assert result_lessons.search_paths(alone, _search_answer(MEMBERS[0])) == []


# ---- the MCP listing -----------------------------------------------------------


def _schemas(profile: str | None) -> dict[str, dict[str, Any]]:
    from server.transport import mcp_tools as mt
    from server.transport.mcp_schemas import DEFAULT_SCHEMA_PROFILE

    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", "coding")
    monkey.setattr(settings, "mcp_schema_profile", DEFAULT_SCHEMA_PROFILE)
    try:
        tools = asyncio.run(mt._tools_descriptor(schema_profile=profile))
    finally:
        monkey.undo()
    return {t["name"]: t["inputSchema"]["properties"] for t in tools}


@pytest.mark.parametrize("tool", ["loom_code_search", "loom_code_grep", "loom_code_symbol"])
def test_the_compact_listings_leave_repo_group_out(tool: str) -> None:
    assert "repo_group" in _schemas(None)[tool]
    for profile in ("compact", "plugin"):
        assert "repo_group" not in _schemas(profile).get(tool, {}), profile
