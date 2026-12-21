"""The memory reads the code plane serves from: code.search's recent-directory
tie-break reads the user's files through memory, one parent per directory; a symbol
card's lessons are the memories linked to it, from the caller's lesson scope, each
with the state of its code on the branch read."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain.declaration import fingerprint_version
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    bind_request_read_filters,
)
from server.memory.app import code_plane_reads
from server.memory.store.code_links import LINK_COLS
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return self.rows


@pytest.mark.asyncio
async def test_user_file_dirs_are_each_parent_once_in_path_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([{"f": "a/b/x.py"}, {"f": "a/b/y.py"}, {"f": "a/c.py"}, {"f": "top.py"}])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    dirs = await code_plane_reads.user_file_dirs("o", "u", None, scope=WHOLE_NAMESPACE)
    assert dirs == ["a/b", "a", "top.py"]
    ((sql, params),) = ch.calls
    assert "FROM loom.memory FINAL" in sql and "tombstoned_at IS NULL" in sql
    assert params == {"org": "o", "uid": "u", "lim": 200}


@pytest.mark.asyncio
async def test_user_file_dirs_read_only_the_callers_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.search import handler
    from tests.unit.principals import acting_as, principal

    ch = _CH([{"f": "a/x.py"}])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def _mine(org: str, subject: str | None = None) -> list[str]:
        return ["ns1"]

    monkeypatch.setattr("server.auth.context.resolve_my_namespaces", _mine)
    handler._RECENT_DIR_CACHE.clear()
    with acting_as(principal("viewer", org="o", namespaces=("ns1",))):
        assert await handler._user_recent_dirs("o", "u") == ["a"]
    ((sql, params),) = ch.calls
    assert "namespace IN {nss:Array(String)}" in sql and params["nss"] == ["ns1"]
    # A caller with no readable namespace reads nothing.
    assert await code_plane_reads.user_file_dirs("o", "u", (), scope=WHOLE_NAMESPACE) == []
    assert len(ch.calls) == 1


def _recent_dirs_setup(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _CH]:
    from server.code.app.search import handler

    ch = _CH([{"f": "a/x.py"}])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def _mine(org: str, subject: str | None = None) -> list[str]:
        return ["ns1"]

    monkeypatch.setattr("server.auth.context.resolve_my_namespaces", _mine)
    handler._RECENT_DIR_CACHE.clear()
    return handler, ch


@pytest.mark.asyncio
async def test_recent_dirs_read_only_the_own_session_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.principals import acting_as, principal

    handler, ch = _recent_dirs_setup(monkeypatch)
    auth = principal("viewer", org="o", namespaces=("ns1",))
    try:
        with acting_as(auth):
            bind_request_read_filters(auth, ReadFilters("own_session", "u", "s1"))
            assert await handler._user_recent_dirs("o", "u") == ["a"]
    finally:
        bind_request_read_filters(None, WHOLE_NAMESPACE)
    ((sql, params),) = ch.calls
    assert "session_id = {scope_sid:String}" in sql
    assert params["scope_sid"] == "s1" and params["scope_uid"] == "u"


@pytest.mark.asyncio
async def test_two_sessions_never_share_a_recent_dirs_cache_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.principals import acting_as, principal

    handler, ch = _recent_dirs_setup(monkeypatch)
    auth = principal("viewer", org="o", namespaces=("ns1",))
    try:
        with acting_as(auth):
            for sid in ("s1", "s2"):
                bind_request_read_filters(auth, ReadFilters("own_session", "u", sid))
                await handler._user_recent_dirs("o", "u")
    finally:
        bind_request_read_filters(None, WHOLE_NAMESPACE)
    assert [params["scope_sid"] for _, params in ch.calls] == ["s1", "s2"]


@pytest.mark.asyncio
async def test_an_unresolved_read_scope_personalizes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import IdentityIncompleteError
    from tests.unit.principals import acting_as, principal

    handler, ch = _recent_dirs_setup(monkeypatch)
    auth = principal("viewer", org="o", namespaces=("ns1",))
    try:
        with acting_as(auth):
            bind_request_read_filters(auth, IdentityIncompleteError("no session_id"))
            assert await handler._user_recent_dirs("o", "u") == []
    finally:
        bind_request_read_filters(None, WHOLE_NAMESPACE)
    assert ch.calls == []


def test_code_search_runs_as_the_pinned_user_whatever_the_body_says() -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.core.errors import AuthInsufficientError
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates
    from tests.unit.principals import principal

    op = OPERATIONS_BY_NAME["code.search"]
    pinned = principal("viewer", org="o", namespaces=("ns1",), read_user_id="u1")
    try:
        out = gates.read_scope(op, pinned, CodeSearchInput(query="q"))
        assert out.user_id == "u1"  # the user whose recent files break ties
        with pytest.raises(AuthInsufficientError):
            gates.read_scope(op, pinned, CodeSearchInput(query="q", user_id="u2"))
        body = CodeSearchInput(query="q", user_id="u2")
        unpinned = principal("viewer", org="o", namespaces=("ns1",))
        assert gates.read_scope(op, unpinned, body) is body
    finally:
        bind_request_read_filters(None, WHOLE_NAMESPACE)


def _link(mid: str, *, qn: str = "src.a::Reader::read", state: str = "fresh", **kw: Any) -> dict:
    from server.memory.app.code_link_reads import inputs_hash

    return LINK_COLS | {
        "memory_id": mid,
        "namespace": "agent-a",
        "code_namespace": "code-a",
        "inputs_hash": inputs_hash("a" * 64, [], "code-a", "user"),
        "qualified_name": qn,
        "path": kw.get("path", "src/a.py"),
        "former": kw.get("former", []),
        "body_hash": kw.get("body", "h1"),
        "state": state,
        "changed_since": kw.get("since", ""),
        "fingerprint_version": kw.get("version", fingerprint_version()),
        "checked_commit": kw.get("checked", "a" * 40),
        "covered": kw.get("covered", 0),
    }


def _excerpt(mid: str, key: str, *, pinned: int = 0) -> dict:
    return {
        "mid": mid,
        "memory_id": mid,
        "content_sha256": b"a" * 64,
        "user_id": "user",
        "files": [],
        "tags": [],
        "memory_key": key,
        "namespace": "agent-a",
        "excerpt": key,
        "pinned": pinned,
        "confidence": 1.0,
        "created_at": datetime(2026, 3, 2, 10, 0),
    }


async def _lessons(
    monkeypatch,
    links,
    excerpts,
    defs,
    *,
    ns: str = "code-a",
    qn: str = "src.a::Reader::read",
    path: str = "src/a.py",
    parse_s: float = 0.0,
    has_mirror: bool = True,
    checked_ids: set[str] | None = None,
    changed_read: list | None = None,
) -> list:
    from server.code.app import memory_links
    from server.code.domain.anchor import Definition
    from server.memory.store import code_links
    from server.memory.store import code_plane_reads as store

    async def for_paths(org, cns, paths, *, include_former, namespaces):
        assert cns == ["code-a"] and paths == [path] and include_former
        return links

    async def head(org, cns):
        return f"head-of-{cns}"

    async def parsed(org, cns, commit, p, *, named=""):
        # the read namespace's own file at its own head
        assert (cns, commit) == (ns, f"head-of-{ns}")
        await asyncio.sleep(parse_s)
        here = [Definition(dp, q, q.split("::")[-1], body_hash=h) for dp, q, h in defs if dp == p]
        return memory_links.FileAt([], here)

    async def mirror_here(org, cns, commit):
        return has_mirror

    async def served(org, nss, memories, *, limit, changed):
        assert nss == ["agent-a", "code-a"]  # the lesson scope bounds the read
        # each memory is read by the identity its link was made from
        assert set(memories) <= {code_links.linked_memory(a) for a in links}
        assert limit == 3
        if changed_read is not None:
            changed_read.append(set(changed))
        ids = {m[-1] for m in memories}
        return [e for e in excerpts if e["mid"] in ids]

    async def current(org, rows):
        if checked_ids is not None:
            checked_ids.update(a["memory_id"] for a in rows)
        return rows

    monkeypatch.setattr(code_links, "for_paths", for_paths)
    monkeypatch.setattr(memory_links, "indexed_head", head)
    monkeypatch.setattr(memory_links, "parsed", parsed)
    monkeypatch.setattr(memory_links, "mirror_here", mirror_here)

    async def for_memories(org, ids):
        return [link for link in links if link["memory_id"] in ids]

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, n: "code-a")
    monkeypatch.setattr(code_links, "for_memories", for_memories)
    monkeypatch.setattr(store, "served_excerpts", served)
    monkeypatch.setattr("server.memory.app.code_link_reads.current_links", current)
    return await code_plane_reads.lessons_for_symbol(
        "o", ns, qualified_name=qn, paths=[path], namespaces=["agent-a", "code-a"]
    )


@pytest.mark.asyncio
async def test_symbol_lessons_keep_whole_values_and_honor_an_opt_in_budget(monkeypatch) -> None:
    links = [_link("m1"), _link("m2")]
    value = "Keep the original context object. " * 80 + "Source: https://example.com/design#context"
    excerpts = [dict(_excerpt("m1", "long"), excerpt=value), _excerpt("m2", "short")]
    definitions = [("src/a.py", "src.a::Reader::read", "h1")]
    monkeypatch.setattr(settings, "code_result_lessons_tokens", 0)
    whole = await _lessons(monkeypatch, links, excerpts, definitions)
    assert whole[0]["excerpt"] == value
    assert len(whole) == 2
    assert whole[1]["use_guidance"]["next_step"] == "validate_lead"
    monkeypatch.setattr(settings, "code_result_lessons_tokens", 180)
    bounded = await _lessons(monkeypatch, links, excerpts, definitions)
    assert [row["memory_key"] for row in bounded] == ["short"]


@pytest.mark.asyncio
async def test_code_guidance_reads_only_authorized_repository_bindings(monkeypatch) -> None:
    from server.memory.app import code_link_reads

    allowed = _excerpt("m1", "allowed") | {"namespace": "code-a"}
    hidden = _excerpt("m2", "hidden") | {"namespace": "code-hidden"}
    unresolved = _excerpt("m3", "unresolved") | {"namespace": "unbound", "tags": ["repo:abc"]}
    unbound = _excerpt("m4", "unbound") | {"namespace": "unbound"}
    visible = _link("m1", state="changed") | {"namespace": "code-a"}
    stale = _link("m1", state="missing") | {"namespace": "code-a", "inputs_hash": "old"}

    async def readable(org, namespaces):
        assert namespaces == {"code-a", "code-hidden"}
        return {"code-a"}

    async def links(org, ids):
        assert ids == ["m1"]
        return [visible, stale]

    async def checked_head(org, ns):
        assert ns == "code-a"
        return ""

    async def link_cursor(name, *, namespace):
        assert name == "unparsed/o/code-a"
        return ""

    monkeypatch.setattr(
        code_link_reads,
        "code_namespace_for",
        lambda org, ns, tags: ns if ns.startswith("code-") else "",
    )
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(code_link_reads.code, "checked_head", checked_head)
    monkeypatch.setattr(code_link_reads.code, "link_cursor", link_cursor)
    monkeypatch.setattr(code_link_reads.store, "for_memories", links)
    assert await code_link_reads.guidance_code_states(
        "o", [allowed, hidden, unresolved, unbound]
    ) == ["changed", "unknown", "unknown", "not_applicable"]


@pytest.mark.parametrize("state", ["fresh", "moved", "pending"])
async def test_positive_code_guidance_waits_for_the_indexed_head(monkeypatch, state) -> None:
    from server.memory.app import code_link_reads

    row = _excerpt("m1", "allowed")
    indexed = "a" * 40
    checked = indexed
    fetched = "b" * 40
    unparsed = ""
    covered = 0
    at_head = False
    on_history = True
    complete_during_read = False
    asked = 0

    async def readable(org, namespaces):
        assert namespaces == {"code-a"}
        return namespaces

    async def links(org, ids):
        nonlocal checked
        if complete_during_read:
            checked = indexed
        return [_link("m1", state=state, checked=indexed if at_head else "c" * 40, covered=covered)]

    async def all_state_many(pairs):
        assert pairs == [("o", "code-a")]
        return {
            ("o", "code-a"): {
                "clone_head": {"value": fetched, "detail": "main"},
                "git_head": {"value": indexed},
            },
        }

    async def checked_head(org, ns):
        return checked

    async def link_cursor(name, *, namespace):
        return unparsed

    async def descends(org, ns, ancestor, descendant):
        nonlocal asked
        asked += 1
        return on_history

    monkeypatch.setattr(code_link_reads.code, "descends", descends)
    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda *_: "code-a")
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(code_link_reads.store, "for_memories", links)
    monkeypatch.setattr(
        code_link_reads.code, "repo_for_namespace", lambda *_: SimpleNamespace(git_branch="main")
    )
    monkeypatch.setattr(
        code_link_reads.code, "CodeRepo", lambda: SimpleNamespace(all_state_many=all_state_many)
    )
    monkeypatch.setattr(code_link_reads.code, "checked_head", checked_head)
    monkeypatch.setattr(code_link_reads.code, "link_cursor", link_cursor)
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]
    indexed = fetched
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]
    complete_during_read = True
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]
    unparsed = '["src/a.py"]'
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]
    unparsed = '["src/other.py"]'
    # an older commit with no coverage may be a link no pass saw, however it was inserted
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]
    covered = 1
    assert await code_link_reads.guidance_code_states("o", [row]) == [
        "unknown" if state == "pending" else state
    ]
    # a covered row from a tip the branch was rewound past is no longer on its history
    on_history = False
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]
    on_history = True
    covered = 0
    at_head = True
    assert await code_link_reads.guidance_code_states("o", [row]) == [
        "unknown" if state == "pending" else state
    ]
    at_head = False
    covered = 1
    # a link the writer parked behind a running pass is unknown even at the checked head
    expected = "unknown" if state == "pending" else state
    assert await code_link_reads.guidance_code_states("o", [row]) == [expected]
    # a link that cannot earn positive guidance costs no git read: a pending state, or a
    # path still owed a recheck
    asked = 0
    unparsed = '["src/a.py"]'
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]
    assert asked == 0


async def test_guidance_judges_a_late_link_by_the_row_it_classified(monkeypatch) -> None:
    """The catch-up rewrites a late link at the head while guidance reads it: the coverage
    that decides is on the row guidance classified, so it stays unknown."""
    from server.memory.app import code_link_reads

    head = "a" * 40
    reads = 0

    async def readable(org, namespaces):
        return namespaces

    async def links(org, ids):
        nonlocal reads
        reads += 1
        # the first read sees the late link (built at another commit, never covered); a
        # second read would see the catch-up's rewrite at the head
        return [_link("m1", checked="c" * 40 if reads == 1 else head)]

    async def link_cursor(name, *, namespace):
        return ""

    async def checked_head(org, ns):
        return head

    async def all_state_many(pairs):
        return {("o", "code-a"): {"clone_head": {"value": head}, "git_head": {"value": head}}}

    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda *_: "code-a")
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(code_link_reads.store, "for_memories", links)
    monkeypatch.setattr(
        code_link_reads.code, "repo_for_namespace", lambda *_: SimpleNamespace(git_branch="main")
    )
    monkeypatch.setattr(
        code_link_reads.code, "CodeRepo", lambda: SimpleNamespace(all_state_many=all_state_many)
    )
    monkeypatch.setattr(code_link_reads.code, "checked_head", checked_head)
    monkeypatch.setattr(code_link_reads.code, "link_cursor", link_cursor)
    assert await code_link_reads.guidance_code_states("o", [_excerpt("m1", "allowed")]) == [
        "unknown"
    ]
    assert reads == 1


async def test_guidance_reads_the_checkpoint_and_the_links_under_sequential_reads(
    monkeypatch,
) -> None:
    """A replica that lags the checkpoint shows the link as it was before the pass that
    advanced the head covered it; both reads ask for sequential consistency, which the
    lagging replica cannot answer stale."""
    from server.core.ch import sequential_reads_active
    from server.memory.app import code_link_reads

    head = "a" * 40
    seen_active: list[bool] = []

    async def readable(org, namespaces):
        return namespaces

    async def links(org, ids):
        seen_active.append(sequential_reads_active())
        lagging = not sequential_reads_active()
        return [_link("m1", checked="c" * 40, covered=0 if lagging else 1)]

    async def checked_head(org, ns):
        seen_active.append(sequential_reads_active())
        return head

    async def link_cursor(name, *, namespace):
        return ""

    async def descends(org, ns, ancestor, descendant):
        return True

    async def all_state_many(pairs):
        return {
            ("o", "code-a"): {
                "clone_head": {"value": head, "detail": "main"},
                "git_head": {"value": head},
            }
        }

    monkeypatch.setattr(code_link_reads.code, "descends", descends)

    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda *_: "code-a")
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(code_link_reads.store, "for_memories", links)
    monkeypatch.setattr(
        code_link_reads.code, "repo_for_namespace", lambda *_: SimpleNamespace(git_branch="main")
    )
    monkeypatch.setattr(
        code_link_reads.code, "CodeRepo", lambda: SimpleNamespace(all_state_many=all_state_many)
    )
    monkeypatch.setattr(code_link_reads.code, "checked_head", checked_head)
    monkeypatch.setattr(code_link_reads.code, "link_cursor", link_cursor)
    assert await code_link_reads.guidance_code_states("o", [_excerpt("m1", "allowed")]) == ["fresh"]
    assert seen_active == [True, True]


def _two_memories(monkeypatch, links, *, owed: str = "", descends=None) -> None:
    from server.memory.app import code_link_reads

    head = "a" * 40

    async def readable(org, namespaces):
        return namespaces

    async def for_memories(org, ids):
        return links

    async def checked_head(org, ns):
        return head

    async def link_cursor(name, *, namespace):
        return owed

    async def all_state_many(pairs):
        return {
            ("o", "code-a"): {
                "clone_head": {"value": head, "detail": "main"},
                "git_head": {"value": head},
            }
        }

    async def yes(org, ns, ancestor, descendant):
        return True

    monkeypatch.setattr(code_link_reads.code, "descends", descends or yes)
    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda *_: "code-a")
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(code_link_reads.store, "for_memories", for_memories)
    monkeypatch.setattr(
        code_link_reads.code, "repo_for_namespace", lambda *_: SimpleNamespace(git_branch="main")
    )
    monkeypatch.setattr(
        code_link_reads.code, "CodeRepo", lambda: SimpleNamespace(all_state_many=all_state_many)
    )
    monkeypatch.setattr(code_link_reads.code, "checked_head", checked_head)
    monkeypatch.setattr(code_link_reads.code, "link_cursor", link_cursor)


@pytest.mark.asyncio
async def test_a_slow_history_read_does_not_wipe_an_at_head_memory(monkeypatch) -> None:
    """Search bounds guidance at 0.2 seconds; the history deadline fires first, so the
    memory checked at the head keeps its state when another memory's pair is slow."""
    import asyncio

    from server.memory.app import code_link_reads

    async def slow(org, ns, ancestor, descendant):
        await asyncio.sleep(30)
        return True

    links = [
        _link("m1", checked="a" * 40),
        _link("m2", checked="c" * 40, covered=1),
    ]
    _two_memories(monkeypatch, links, descends=slow)
    rows = [_excerpt("m1", "one"), _excerpt("m2", "two")]
    states = await asyncio.wait_for(code_link_reads.guidance_code_states("o", rows), 0.2)
    assert states == ["fresh", "unknown"]


@pytest.mark.asyncio
async def test_a_head_that_advances_during_ancestry_reads_unknown(monkeypatch) -> None:
    from server.memory.app import code_link_reads

    heads = {"code-a": "a" * 40}

    async def descends(org, ns, ancestor, descendant):
        heads["code-a"] = "b" * 40
        return True

    async def caught_up(org, namespaces):
        return dict(heads)

    links = [_link("m1", checked="c" * 40, covered=1)]
    _two_memories(monkeypatch, links, descends=descends)
    monkeypatch.setattr(code_link_reads.code, "caught_up_heads", caught_up)
    assert await code_link_reads.guidance_code_states("o", [_excerpt("m1", "one")]) == ["unknown"]


@pytest.mark.asyncio
async def test_a_head_that_advances_while_history_times_out_reads_unknown(monkeypatch) -> None:
    import asyncio

    from server.memory.app import code_link_reads

    heads = {"code-a": "a" * 40}

    async def slow(org, ns, ancestor, descendant):
        heads["code-a"] = "b" * 40
        await asyncio.sleep(30)
        return True

    async def caught_up(org, namespaces):
        return dict(heads)

    links = [_link("m1", checked="a" * 40), _link("m2", checked="c" * 40, covered=1)]
    _two_memories(monkeypatch, links, descends=slow)
    monkeypatch.setattr(code_link_reads.code, "caught_up_heads", caught_up)
    rows = [_excerpt("m1", "one"), _excerpt("m2", "two")]
    states = await asyncio.wait_for(code_link_reads.guidance_code_states("o", rows), 0.2)
    assert states == ["unknown", "unknown"]


@pytest.mark.asyncio
async def test_a_memory_owed_a_recheck_spends_no_history_read(monkeypatch) -> None:
    """One owed link rules out the whole memory, so its clean links take no pair slot."""
    from server.memory.app import code_link_reads

    asked: list[str] = []

    async def descends(org, ns, ancestor, descendant):
        asked.append(ancestor)
        return True

    links = [
        _link("m1", qn="a::A::x", path="src/owed.py", checked="c" * 40, covered=1),
        _link("m1", qn="a::A::y", path="src/clean.py", checked="d" * 40, covered=1),
    ]
    _two_memories(monkeypatch, links, owed='["src/owed.py"]', descends=descends)
    assert await code_link_reads.guidance_code_states("o", [_excerpt("m1", "one")]) == ["unknown"]
    assert asked == []


@pytest.mark.asyncio
async def test_code_gone_from_trunk_still_teaches_the_branch_that_has_it(monkeypatch) -> None:
    links = [_link("m1", state="missing", since="c3")]
    excerpts = [_excerpt("m1", "k1")]
    assert await _lessons(monkeypatch, links, excerpts, []) == []  # trunk: the code is gone
    branch = [("src/a.py", "src.a::Reader::read", "h1")]
    (lesson,) = await _lessons(monkeypatch, links, excerpts, branch, ns="code-a-26-8")
    assert (lesson["memory_key"], lesson["code_state"]) == ("k1", "fresh")


@pytest.mark.asyncio
async def test_a_lesson_reads_changed_where_the_definition_differs_from_the_linked_one(
    monkeypatch,
) -> None:
    links = [_link("m1", body="h1"), _link("m2", body="h0", state="changed", since="c2")]
    excerpts = [_excerpt("m1", "k1"), _excerpt("m2", "k2", pinned=1)]
    trunk = [("src/a.py", "src.a::Reader::read", "h1")]
    changed_read: list = []
    out = await _lessons(monkeypatch, links, excerpts, trunk, changed_read=changed_read)
    assert [(o["memory_key"], o["code_state"], o["changed_since"]) for o in out] == [
        ("k1", "fresh", ""),
        ("k2", "changed", "c2"),
    ]
    # each says the day it was first written beside its state
    assert {o["first_written"] for o in out} == {"2026-03-02"}
    assert changed_read == [{"m2"}]  # the read ranks a changed memory last before its cut
    # a branch still holding the definition k2 was written against reads it fresh
    branch = [("src/a.py", "src.a::Reader::read", "h0")]
    out = await _lessons(monkeypatch, links, excerpts, branch, ns="code-a-26-8")
    assert {o["memory_key"]: o["code_state"] for o in out} == {"k1": "changed", "k2": "fresh"}
    assert out[0]["use_guidance"]["freshness"]["code"] == "changed"
    assert out[1]["use_guidance"]["freshness"]["code"] == "changed"
    assert out[1]["use_guidance"]["next_step"] == "recheck_source"


@pytest.mark.asyncio
async def test_symbol_lesson_ignores_a_link_for_a_different_value(monkeypatch) -> None:
    links = [_link("m1")]
    excerpts = [_excerpt("m1", "k1") | {"content_sha256": b"b" * 64}]
    definitions = [("src/a.py", "src.a::Reader::read", "h1")]
    assert await _lessons(monkeypatch, links, excerpts, definitions) == []


@pytest.mark.asyncio
async def test_a_slow_branch_parse_serves_the_lesson_as_trunk_has_it(monkeypatch) -> None:
    links = [_link("m1", body="h0", state="changed", since="c2") | {"suggestion": "s"}]
    branch = [("src/a.py", "src.a::Reader::read", "h0")]
    slow = settings.memory_code_plane_parse_timeout_s * 2
    (lesson,) = await _lessons(
        monkeypatch, links, [_excerpt("m1", "k1")], branch, ns="code-a-26-8", parse_s=slow
    )
    assert (lesson["code_state"], lesson["suggestion"]) == ("changed", "s")


@pytest.mark.asyncio
async def test_a_host_still_cloning_the_mirror_serves_the_lesson_as_trunk_has_it(
    monkeypatch,
) -> None:
    links = [_link("m1", body="h0", state="changed", since="c2") | {"suggestion": "s"}]
    branch = [("src/a.py", "src.a::Reader::read", "h0")]
    (lesson,) = await _lessons(
        monkeypatch, links, [_excerpt("m1", "k1")], branch, ns="code-a-26-8", has_mirror=False
    )
    assert (lesson["code_state"], lesson["suggestion"]) == ("changed", "s")


@pytest.mark.asyncio
async def test_a_fallback_to_trunks_state_gives_no_positive_guidance(monkeypatch) -> None:

    branch = [("src/a.py", "src.a::Reader::read", "h1")]

    for kw in ({"parse_s": settings.memory_code_plane_parse_timeout_s * 2}, {"has_mirror": False}):
        (lesson,) = await _lessons(
            monkeypatch, [_link("m1")], [_excerpt("m1", "k1")], branch, ns="code-a-26-8", **kw
        )

        assert (
            lesson["code_state"] == "fresh"
        )  # the recorded link state; only the guidance is held back

        assert lesson["use_guidance"]["freshness"]["code"] == "unknown"

        assert lesson["use_guidance"]["next_step"] != "follow_if_applicable"


@pytest.mark.asyncio
async def test_a_lesson_is_the_symbols_own_not_a_namesakes(monkeypatch) -> None:
    links = [_link("m1", qn="src.a::Writer::read"), _link("m2"), _link("m3")]
    defs = [("src/a.py", "src.a::Reader::read", "h1"), ("src/a.py", "src.a::Writer::read", "h1")]
    out = await _lessons(monkeypatch, links, [_excerpt("m1", "k1"), _excerpt("m2", "k2")], defs)
    assert [(o["memory_key"], o["code_state"]) for o in out] == [("k2", "fresh")]


@pytest.mark.asyncio
async def test_symbol_lessons_skip_live_reads_for_unrelated_names(monkeypatch) -> None:
    links = [_link("m1", qn="src.a::Reader::write"), _link("m2")]
    definitions = [("src/a.py", "src.a::Reader::read", "h1")]
    checked: set[str] = set()
    (lesson,) = await _lessons(
        monkeypatch,
        links,
        [_excerpt("m1", "other"), _excerpt("m2", "linked")],
        definitions,
        checked_ids=checked,
    )
    assert lesson["memory_key"] == "linked"
    assert checked == {"m2"}


@pytest.mark.asyncio
async def test_a_lesson_keeps_the_namespace_and_the_enclosing_type(monkeypatch) -> None:
    path = "src/reader.cpp"
    links = [
        _link("m1", qn="first::Reader::read_rows", path=path),
        _link("m2", qn="second::Reader::read_rows", path=path),
    ]
    defs = [(path, "first::Reader::read_rows", "h1"), (path, "second::Reader::read_rows", "h1")]
    out = await _lessons(
        monkeypatch,
        links,
        [_excerpt("m1", "k1"), _excerpt("m2", "k2")],
        defs,
        qn="first::Reader::read_rows",
        path=path,
    )
    assert [o["memory_key"] for o in out] == ["k1"]


@pytest.mark.asyncio
async def test_the_compiler_tiers_module_name_still_finds_the_definition(monkeypatch) -> None:
    # the compiler tier names the module `a`; tree-sitter names it by its path `src.a`
    defs = [("src/a.py", "src.a::Reader::read", "h1"), ("src/a.py", "src.a::read", "h1")]
    links = [_link("m1"), _link("m2", qn="src.a::read")]
    excerpts = [_excerpt("m1", "k1"), _excerpt("m2", "k2")]
    out = await _lessons(monkeypatch, links, excerpts, defs, qn="a.Reader.read")
    assert [o["memory_key"] for o in out] == ["k1"]  # not the module's own `read`


@pytest.mark.asyncio
async def test_a_branch_without_the_move_still_gets_the_lesson(
    monkeypatch,
) -> None:
    moved = _link(
        "m1",
        qn="src.b::Reader::read",
        path="src/b.py",
        former=[{"path": "src/a.py", "name": "src.a::Reader::read", "hash": "h1"}],
        state="moved",
    )
    branch = [("src/a.py", "src.a::Reader::read", "h1")]
    out = await _lessons(monkeypatch, [moved], [_excerpt("m1", "k1")], branch, ns="code-a-26-8")
    assert {o["memory_key"]: o["code_state"] for o in out} == {"k1": "fresh"}


def _renamed(mid: str, state: str = "moved", **kw: Any) -> dict:
    """A link written against `src.a::Reader::fetch`, now `src.a::Reader::read`."""
    was = {"path": "src/a.py", "name": "src.a::Reader::fetch", "hash": "h1"}
    link = _link(mid, state=state, former=[was], **kw)
    return link | {"start_line": 12, "end_line": 40, "code_namespace": "code-a"}


_RENAMED = {
    "code_namespace": "code-a",
    "path": "src/a.py",
    "symbol": "src.a::Reader::read",
    "start_line": 12,
    "end_line": 40,
    "state": "moved",
    "was_path": "src/a.py",
    "was_symbol": "src.a::Reader::fetch",
}


@pytest.mark.asyncio
async def test_a_lesson_names_what_the_memory_was_written_as_when_the_code_was_renamed(
    monkeypatch,
) -> None:
    from server.code.domain.anchor import Definition

    links = [_renamed("m1"), _renamed("m2", "changed", body="h0", since="c2"), _link("m3")]
    excerpts = [_excerpt("m1", "k1"), _excerpt("m2", "k2"), _excerpt("m3", "k3")]
    # where the branch's files cannot be read, the lesson is as trunk's last check left it
    out = await _lessons(monkeypatch, links, excerpts, [], has_mirror=False, ns="code-a-26-8")
    assert {o["memory_key"]: o.get("code_moved") for o in out} == {
        "k1": [_RENAMED],
        "k2": [_RENAMED | {"state": "changed", "changed_since": "c2"}],
        "k3": None,
    }
    # a read that parsed the file names the lines it found the definition at
    here = {("src/a.py", "src.a::Reader::read"): Definition("src/a.py", "q", "read", "", 30, 58)}
    assert code_plane_reads._moved_here(links[0], "moved", here) == [
        _RENAMED | {"start_line": 30, "end_line": 58}
    ]
    # a branch that still has the code under the old name is told nothing: its text is right
    old = {("src/a.py", "src.a::Reader::fetch"): Definition("src/a.py", "q", "fetch")}
    assert code_plane_reads._moved_here(links[0], "fresh", old) == []


@pytest.mark.asyncio
async def test_a_lesson_names_no_place_in_a_trunk_the_caller_may_not_read(monkeypatch) -> None:
    async def readable(org: str, nss: set[str]) -> set[str]:
        return set()

    monkeypatch.setattr("server.memory.app.code_link_reads.readable_namespaces", readable)
    (lesson,) = await _lessons(
        monkeypatch, [_renamed("m1")], [_excerpt("m1", "k1")], [], has_mirror=False
    )
    assert (lesson["code_state"], "code_moved" in lesson) == ("moved", False)


@pytest.mark.asyncio
async def test_the_lesson_scope_is_the_callers_own_the_teams_and_the_readable_extras(
    monkeypatch,
) -> None:
    from server.auth import authz
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    async def readable(org, ns, role):
        return ns not in ("secret", "code-a")

    monkeypatch.setattr(authz, "row_reach", readable)
    monkeypatch.setattr("server.code.app.memory_links.trunk_namespace", lambda org, n: "code-a")
    set_current_auth(
        AuthInfo(
            subject="alice@x.io",
            org="o",
            namespaces=("team-b", "alice", "bob"),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        nss = await code_plane_reads.lesson_namespaces("o", "code-a-26-8", ["alice", "secret"])
    finally:
        set_current_auth(None)
    # only what the call names (over MCP: the caller's memory home), never a guess from
    # the token; the trunk too only when the caller may read it
    assert nss == ["alice"]


@pytest.mark.asyncio
async def test_lessons_keep_the_named_order_and_read_nothing_when_none_is_readable(
    monkeypatch,
) -> None:
    from server.auth import authz
    from server.code.app import memory_links
    from server.settings import settings

    hidden = {"secret"}

    async def readable(org, ns, role):
        return ns not in hidden

    monkeypatch.setattr(authz, "row_reach", readable)
    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, n: "code-a")
    nss = await code_plane_reads.lesson_namespaces("o", "code-a-26-8", ["bob", "secret", "alice"])
    assert nss == [settings.default_namespace, "bob", "alice", "code-a"]
    hidden.update(nss)
    assert await code_plane_reads.lesson_namespaces("o", "code-a", ["bob"]) == []

    async def no_read(*a, **k):
        raise AssertionError("no lesson namespace is readable: nothing is read")

    monkeypatch.setattr(code_plane_reads.links_store, "for_paths", no_read)
    monkeypatch.setattr(memory_links, "indexed_head", no_read)
    out = await code_plane_reads.lessons_for_symbol(
        "o", "code-a", qualified_name="a::f", paths=["a.py"], namespaces=[]
    )
    assert out == []


async def test_an_mcp_code_read_names_the_callers_memory_home_for_its_lessons(monkeypatch) -> None:
    from server.transport import mcp_call

    async def defaults(auth, client_name=None):
        return {"org": "o", "namespace": "agent-alice-claude", "agent": "claude-code"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", defaults)
    from server.operations.registry import OPERATIONS_BY_NAME

    arguments: dict = {"name": "Reader.read"}
    await mcp_call._bind_caller_identity(OPERATIONS_BY_NAME["code.symbol"], arguments, None, None)
    assert arguments["lesson_namespaces"] == ["agent-alice-claude"]
    named = {"name": "Reader.read", "lesson_namespaces": ["team-x"]}
    await mcp_call._bind_caller_identity(OPERATIONS_BY_NAME["code.symbol"], named, None, None)
    assert named["lesson_namespaces"] == ["team-x"]


def test_a_link_hashed_under_other_rules_reads_its_stored_state_until_rehashed() -> None:
    from server.code.domain.anchor import Definition
    from server.memory.app.code_plane_reads import _lesson_state

    now = Definition("src/a.py", "src.a::Reader::read", "read", body_hash="h-new-rules")
    old = _link("m1", body="h-old-rules", version="0-old")
    assert _lesson_state(old, now, at_current=True, at_anchor=False, on_trunk=True) == "fresh"
    assert (
        _lesson_state(_link("m1", body="h1"), now, at_current=True, at_anchor=False, on_trunk=True)
        == "changed"
    )
    carried = _link("m1", body="h-new-rules") | {"carried": 1}
    assert (
        _lesson_state(carried, now, at_current=True, at_anchor=False, on_trunk=False) == "changed"
    )


def test_a_branch_reads_the_anchored_text_only_at_the_anchored_definition() -> None:
    from server.code.domain.anchor import Definition
    from server.memory.app.code_plane_reads import _lesson_state

    # Reader (limit 3) was renamed to Writer (limit 4), then to Loader (limit 5): the
    # method's own text never changed, its class did
    original = Definition("src/a.py", "src.a::Reader::fetch_rows", "fetch_rows", body_hash="h")
    between = Definition("src/a.py", "src.a::Writer::fetch_rows", "fetch_rows", body_hash="h")
    link = _link("m1", body="h") | {"carried": 1, "anchored_hash": "h", "state": "changed"}

    def state(now, at_anchor):
        return _lesson_state(link, now, at_current=False, at_anchor=at_anchor, on_trunk=False)

    assert state(original, at_anchor=True) == "fresh"  # a branch that still has Reader
    assert state(between, at_anchor=False) == "changed"  # one that has Writer
    # and without a carry, the anchored text counts only where it was anchored
    plain = _link("m1", body="h-edited") | {"anchored_hash": "h"}
    assert (
        _lesson_state(plain, original, at_current=False, at_anchor=True, on_trunk=False) == "fresh"
    )
    assert (
        _lesson_state(plain, between, at_current=False, at_anchor=False, on_trunk=False)
        == "changed"
    )


@pytest.mark.asyncio
async def test_a_lesson_read_whose_parse_gave_up_waiting_is_read_as_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parser that takes a refusal for the file's own answer (a fallback, no error) does
    not turn a busy parse lock into a branch without the symbol."""
    import tree_sitter
    import tree_sitter_go

    from server.code.app import memory_links
    from server.code.domain.extract import bounded_parse

    parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_go.language()))

    def swallowing(path: str, data: bytes, named: str) -> Any:
        try:
            bounded_parse.parse(parser, data)
        except bounded_parse.ParseTimeout:
            pass  # read as a file that defines nothing
        return memory_links.FileAt([], [])

    async def mirror_here(org: str, cns: str, commit: str) -> bool:
        return True

    async def file_bytes(org: str, cns: str, commit: str, path: str) -> bytes:
        return b"package x\nfunc f() {}\n"

    monkeypatch.setattr(memory_links, "mirror_here", mirror_here)
    monkeypatch.setattr(memory_links, "_file_at", file_bytes)
    monkeypatch.setattr(memory_links, "file_at", swallowing)
    monkeypatch.setattr(settings, "memory_code_plane_parse_timeout_s", 5.0)
    real = bounded_parse.LockWait
    # the parse gives up waiting well before the read does
    monkeypatch.setattr(bounded_parse, "LockWait", lambda seconds: real(0.05))
    with bounded_parse._LOCK:  # another parse holds the process's turn
        here = await code_plane_reads._definitions_at("o", "code-a", "h", ["a.go"], "f")
    assert here is None


def test_symbol_request_budget_preserves_source_before_whole_lessons() -> None:
    from server.code.app.symbol.symbol import _budget_definitions
    from server.code.domain.units import CodeUnit

    lesson = {"memory_key": "history/design", "excerpt": "A historical condition. " * 600}
    short = {"memory_key": "history/brief", "excerpt": "Keep the caller context."}
    unit = CodeUnit(
        path="src/context.py",
        symbol="context",
        body="def context():\n    return current\n",
        lessons=[lesson, short],
    )
    kept, tokens, left_out = _budget_definitions([unit], 3000)
    assert len(kept) == 1 and kept[0].body == unit.body and not kept[0].elided
    assert kept[0].lessons == [short] and left_out == 1 and tokens <= 3000
    assert unit.lessons == [lesson, short]
    unlimited, _, left_out = _budget_definitions([unit], 0)
    assert unlimited[0].lessons == [lesson, short] and left_out == 0


async def test_unloaded_code_registry_keeps_recall_guidance_unknown(monkeypatch):
    from server.code.domain.index.repos import RegistryUnread
    from server.memory.app import code_link_reads

    def unavailable(*args):
        raise RegistryUnread("registry unavailable")

    monkeypatch.setattr(code_link_reads, "code_namespace_for", unavailable)
    row = _excerpt("m1", "readable memory") | {"namespace": "code-a"}
    assert await code_link_reads.guidance_code_states("o", [row]) == ["unknown"]


async def test_history_reads_run_a_few_at_a_time(monkeypatch) -> None:
    import asyncio

    from server.memory.app import code_link_reads

    running = peak = 0

    async def descends(org, ns, ancestor, descendant):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return True

    monkeypatch.setattr(code_link_reads.code, "descends", descends)
    n = code_link_reads._HISTORY_PAIRS
    links = [_link("m1", checked=f"{i:040d}", covered=1) for i in range(n)]
    out = await code_link_reads._on_history("o", {"code-a": ("h" * 40, set())}, links)
    assert len(out) == n and all(out.values())
    assert peak <= code_link_reads._HISTORY_READS


async def test_history_reads_stop_at_the_pair_cap(monkeypatch) -> None:
    from server.memory.app import code_link_reads

    asked: list[str] = []

    async def descends(org, ns, ancestor, descendant):
        asked.append(ancestor)
        return True

    monkeypatch.setattr(code_link_reads.code, "descends", descends)
    n = code_link_reads._HISTORY_PAIRS + 5
    links = [_link("m1", checked=f"{i:040d}", covered=1) for i in range(n)]
    out = await code_link_reads._on_history("o", {"code-a": ("h" * 40, set())}, links)
    assert len(asked) == code_link_reads._HISTORY_PAIRS
    assert len(out) == n and sum(out.values()) == code_link_reads._HISTORY_PAIRS


async def test_history_reads_past_the_deadline_read_unknown(monkeypatch) -> None:
    import asyncio
    import time

    from server.memory.app import code_link_reads

    cancelled = 0

    async def descends(org, ns, ancestor, descendant):
        nonlocal cancelled
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled += 1
            raise
        return True

    monkeypatch.setattr(code_link_reads.code, "descends", descends)
    monkeypatch.setattr(code_link_reads, "_HISTORY_DEADLINE", 0.05)
    links = [_link("m1", checked=f"{i:040d}", covered=1) for i in range(3)]
    started = time.monotonic()
    out = await code_link_reads._on_history("o", {"code-a": ("h" * 40, set())}, links)
    assert time.monotonic() - started < 1
    assert len(out) == 3 and not any(out.values())
    assert cancelled == 3


@pytest.mark.parametrize("failing", ["links", "coverage", "indexed_heads", "history"])
async def test_a_guidance_code_read_that_fails_is_named_in_degraded(monkeypatch, failing) -> None:
    """Guidance reads `unknown` when the links, the checked head, the indexed heads or a
    history read cannot be read, and the answer names that it is less certain."""
    from server.memory.app import code_link_reads
    from server.observability import degradations

    async def down(*args, **kwargs):
        raise OSError("store unreachable")

    _two_memories(monkeypatch, [_link("m1", checked="c" * 40, covered=1)])
    if failing == "links":
        monkeypatch.setattr(code_link_reads.store, "for_memories", down)
    elif failing == "coverage":
        monkeypatch.setattr(code_link_reads.code, "checked_head", down)
    elif failing == "indexed_heads":
        monkeypatch.setattr(code_link_reads.code, "caught_up_heads", down)
    else:
        monkeypatch.setattr(code_link_reads.code, "descends", down)
    degradations.begin()
    assert await code_link_reads.guidance_code_states("o", [_excerpt("m1", "one")]) == ["unknown"]
    assert degradations.current() == ["use_guidance: code_state_unknown (OSError)"]


async def test_a_guidance_code_read_that_answers_names_nothing(monkeypatch) -> None:
    from server.memory.app import code_link_reads
    from server.observability import degradations

    _two_memories(monkeypatch, [_link("m1", checked="c" * 40, covered=1)])
    degradations.begin()
    assert await code_link_reads.guidance_code_states("o", [_excerpt("m1", "one")]) == ["fresh"]
    assert degradations.current() == []


async def test_history_reads_past_the_deadline_are_named_in_degraded(monkeypatch) -> None:
    import asyncio

    from server.memory.app import code_link_reads
    from server.observability import degradations

    async def slow(org, ns, ancestor, descendant):
        await asyncio.sleep(30)
        return True

    monkeypatch.setattr(code_link_reads.code, "descends", slow)
    monkeypatch.setattr(code_link_reads, "_HISTORY_DEADLINE", 0.05)
    degradations.begin()
    links = [_link("m1", checked="c" * 40, covered=1)]
    out = await code_link_reads._on_history("o", {"code-a": ("h" * 40, set())}, links)
    assert not any(out.values())
    assert degradations.current() == ["use_guidance: code_state_unknown (TimeoutError)"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_undecided_rows_left_out(tmp_path: Path) -> None:
    """A lesson shown on a symbol is standing guidance: an idea nobody decided is no
    lesson, and a pinned one prints the option alone."""
    from server.memory.store.code_plane_reads import served_excerpts

    ids = {
        "idea": "11111111-0000-0000-0000-000000000001",
        "pinned": "11111111-0000-0000-0000-000000000002",
    }
    tags = "['source:claude-code', 'source_role:assistant']"
    hedged = json.dumps("Pin exact versions — floated by the assistant")
    ch = KeptCH(tmp_path, ddl("memory"))
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, tags, pinned) VALUES "
        + ", ".join(
            f"('o', 'ns', 'a', '-', '-', '{key}', '{mid}', 'preference', '{hedged}', 1, {tags}, "
            f"{int(key == 'pinned')})"
            for key, mid in ids.items()
        )
    )
    linked = [("ns", "a", "-", "-", key, mid) for key, mid in ids.items()]
    rows = await served_excerpts("o", ["ns"], linked, limit=5, ch=ch)
    assert [r["memory_key"] for r in rows] == ["pinned"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_refuted_and_set_aside_rows_left_out(tmp_path: Path) -> None:
    """A refuted hypothesis or a set-aside experiment is no lesson either, pinned or not:
    a code read shows only the standing row."""
    from server.memory.store.code_plane_reads import served_excerpts

    kinds = {  # key -> (memory_type, tags)
        "standing": ("semantic", "[]"),
        "hyp:cache": ("hypothesis", "['kind-status:refuted', 'kind-status-by:writer']"),
        "exp:batch": ("experiment", "['set-aside:priority', 'set-aside-on:2026-12-14']"),
    }
    ids = {key: f"22222222-0000-0000-0000-{n:012d}" for n, key in enumerate(kinds, 1)}
    ch = KeptCH(tmp_path, ddl("memory"))
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, tags, pinned) VALUES "
        + ", ".join(
            f"('o', 'ns', 'a', '-', '-', '{key}', '{ids[key]}', '{kind}', 'v', 1, {tags}, "
            f"{int(key != 'standing')})"
            for key, (kind, tags) in kinds.items()
        )
    )
    linked = [("ns", "a", "-", "-", key, mid) for key, mid in ids.items()]
    rows = await served_excerpts("o", ["ns"], linked, limit=5, ch=ch)
    assert [r["memory_key"] for r in rows] == ["standing"]


@pytest.mark.asyncio
async def test_symbol_lesson_keep_after_event_clears_recheck(monkeypatch) -> None:
    """A lesson whose memory a merged PR made out of date asks for a recheck until its
    writer keeps the text after the merge: the lesson's row carries `verified_at`."""
    from tests.unit.event_ref_fakes import MERGED_AT, WIDGETS_TAG, pr_12_merged

    definitions = [("src/a.py", "src.a::Reader::read", "h1")]
    for verified_at, recheck in ((datetime(2026, 12, 8), True), (datetime(2026, 12, 10), False)):
        assert (verified_at < MERGED_AT) is recheck
        row = _excerpt("m1", "auth") | {
            "tags": [WIDGETS_TAG],
            "status_text": "active",
            "verified_by": "human:ana",
            "verified_sha256": "a" * 64,
            "verified_at": verified_at,
        }
        pr_12_merged(monkeypatch, [row], cns="code-a")
        (lesson,) = await _lessons(monkeypatch, [_link("m1")], [row], definitions)
        assert ("event_recheck_needed" in lesson["use_guidance"]["reasons"]) is recheck


# ---- the decisions a drafted document lists ----

_AT = datetime(2026, 3, 2, 9)
_H = "a" * 64


def _decision_row(key: str, agent: str = "claude", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "memory_key": key,
        "memory_id": f"id-{key}-{agent}",
        "namespace": "code-shop",
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "version": 1,
        "content_sha256": _H,
        "memory_type": "decision",
        "tags": ["decision", "decision:decided"],
        "pinned": 0,
        "verified_by": "",
        "verified_sha256": "",
        "sensitivity": "low",
        "files": ["svc/a.py"],
    }
    return row | over


def _record(key: str, agent: str = "claude", user: str = "-", **payload: Any) -> Any:
    from server.memory.store.records import DecisionRecord

    body = {"scenario": f"scenario of {key}", "outcome": f"outcome of {key}"} | payload
    return DecisionRecord(key, json.dumps(body), _AT, False, f"r-{key}", (agent, user, "-"))


def _scope_world(
    monkeypatch: pytest.MonkeyPatch,
    decided: list[dict[str, Any]],
    records: list[Any],
    *,
    undecided: int = 0,
    heads: Any = None,
) -> list[list[str]]:
    from server.memory.app import for_file
    from server.memory.store import code_plane_reads as reads
    from server.memory.store import records as records_store

    asked: list[list[str]] = []

    async def scope_decided(org: str, trunk: str, **kw: Any) -> list[dict[str, Any]]:
        assert kw == {"path": "svc", "exact": "", "prefix": "svc/", "limit": kw["limit"]}
        return decided[: kw["limit"]]

    async def scope_undecided_count(org: str, trunk: str, **kw: Any) -> int:
        return undecided

    async def active(org: str, ns: str, keys: list[str], **_: Any) -> list[Any]:
        asked.append(list(keys))
        return [r for r in records if r.memory_key in keys]

    async def current(org: str, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        return (heads(rows) if heads else rows), 0

    monkeypatch.setattr(reads, "scope_decided", scope_decided)
    monkeypatch.setattr(reads, "scope_undecided_count", scope_undecided_count)
    monkeypatch.setattr(records_store, "active_decision_records", active)
    monkeypatch.setattr(for_file, "current_file_rows", current)
    return asked


def _in_scope(limit: int = 200) -> Any:
    from server.code.domain.draft_doc import Scope

    return asyncio.run(
        code_plane_reads.decisions_in_scope("o", "code-shop", scope=Scope("svc", True), limit=limit)
    )


def test_scope_decisions_list_and_count_are_read_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [f"decision:{n:016x}" for n in range(5)]
    _scope_world(
        monkeypatch, [_decision_row(k) for k in keys], [_record(k) for k in keys], undecided=500
    )
    found = _in_scope(limit=5)
    assert found.truncated is True and found.undecided == 500
    assert [d.key for d in found.listed] == keys
    assert _in_scope(limit=6).truncated is False


def test_a_merged_head_the_statement_would_leave_out_is_not_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = [f"decision:{n:016x}" for n in range(1, 5)]

    def heads(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            rows[0] | {"user_id": "u1"},
            rows[1] | {"tags": ["decision", "decision:proposed"]},
            rows[2] | {"tags": [*rows[2]["tags"], "set-aside:priority"]},
            rows[3],
        ]

    _scope_world(
        monkeypatch,
        [_decision_row(k) for k in keys],
        [_record(k) for k in keys],
        undecided=4,
        heads=heads,
    )
    found = _in_scope()
    assert [d.key for d in found.listed] == [keys[3]]
    assert found.undecided == 4


def test_the_line_text_is_the_active_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.domain.decision_statement import memory_value

    payload = {"scenario": "retry delay", "outcome": "use backoff"}
    row = _decision_row("decision:00000000000000aa", value=memory_value(payload))
    _scope_world(monkeypatch, [row], [_record("decision:00000000000000aa", **payload)])
    (listed,) = _in_scope().listed
    assert listed.record["scenario"] == "retry delay"
    assert listed.record["outcome"] == "use backoff"


def test_two_team_writers_give_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "decision:00000000000000d0"
    rows = [_decision_row(key, "agent-b"), _decision_row(key, "agent-a")]
    asked = _scope_world(monkeypatch, rows, [_record(key, "agent-b")])
    found = _in_scope()
    assert [d.key for d in found.listed] == [key]
    assert asked == [[key]]


def test_a_user_scoped_record_over_a_team_row_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "decision:00000000000000d0"
    # The user's own row is not read: the statement shows no user-scoped row.
    asked = _scope_world(monkeypatch, [_decision_row(key)], [_record(key, "claude", "U")])
    assert _in_scope().listed == ()
    assert asked == [[key]]


def test_a_key_without_an_active_record_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _scope_world(monkeypatch, [_decision_row("decision:00000000000000d0")], [])
    assert _in_scope().listed == ()


def test_the_newest_of_two_active_records_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.store.records import DecisionRecord

    key = "decision:00000000000000d0"
    old = DecisionRecord(key, '{"scenario": "old"}', _AT, False, "r1", ("claude", "-", "-"))
    new = old._replace(record_json='{"scenario": "new"}', created_at=_AT.replace(hour=10))
    _scope_world(monkeypatch, [_decision_row(key)], [new, old])
    (listed,) = _in_scope().listed
    assert listed.record["scenario"] == "new"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_scope_statements_read_files_and_links(tmp_path: Path) -> None:
    """The decided list and the undecided count of a scope: a file under it, an absolute
    path ending in one, the directory itself or a code link to a file of it; never a
    sibling directory sharing its prefix, a bare file name, a private, sensitive,
    superseded or set-aside row, or another namespace's."""
    from server.memory.store import code_plane_reads as reads

    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_code_links"))
    decided = "['decision', 'decision:decided']"
    proposed = "['decision', 'decision:proposed']"
    aside = "'set-aside:priority', 'set-aside-on:2026-12-14'"
    decided_aside = f"['decision', 'decision:decided', {aside}]"
    proposed_aside = f"['decision', 'decision:proposed', {aside}]"
    rows = {  # key -> (files, tags, user_id, sensitivity, status, namespace)
        "under": ("['svc/a.py']", decided, "-", "low", "active", "code-shop"),
        "absolute": ("['/home/u/shop/svc/b.py']", decided, "-", "low", "active", "code-shop"),
        "dir": ("['svc']", decided, "-", "low", "active", "code-shop"),
        "linked": ("[]", decided, "-", "low", "active", "code-shop"),
        "sibling": ("['svcx/a.py']", decided, "-", "low", "active", "code-shop"),
        "bare": ("['a.py']", decided, "-", "low", "active", "code-shop"),
        "user": ("['svc/a.py']", decided, "u1", "low", "active", "code-shop"),
        "medium": ("['svc/a.py']", decided, "-", "medium", "active", "code-shop"),
        "superseded": ("['svc/a.py']", decided, "-", "low", "superseded", "code-shop"),
        "elsewhere": ("['svc/a.py']", decided, "-", "low", "active", "team"),
        "open1": ("['svc/a.py']", proposed, "-", "low", "active", "code-shop"),
        "open2": ("['svc/c.py']", proposed, "-", "low", "active", "code-shop"),
        "open_user": ("['svc/a.py']", proposed, "u1", "low", "active", "code-shop"),
        "aside": ("['svc/a.py']", decided_aside, "-", "low", "active", "code-shop"),
        "open_aside": ("['svc/c.py']", proposed_aside, "-", "low", "active", "code-shop"),
    }
    ids = {key: f"00000000-0000-4000-8000-{n:012d}" for n, key in enumerate(rows, 1)}
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, tags, files, sensitivity, status) VALUES "
        + ", ".join(
            f"('o', '{ns}', 'a', '{user}', '-', '{key}', '{ids[key]}', 'decision', 'v', 1, "
            f"{tags}, {files}, '{level}', '{status}')"
            for key, (files, tags, user, level, status, ns) in rows.items()
        )
    )
    await ch.execute(
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        f"namespace, memory_id, memory_key, state) VALUES ('o', 'code-shop', 'svc/d.py', "
        f"'svc.d.f', 'code-shop', '{ids['linked']}', 'linked', 'fresh')"
    )
    where = {"path": "svc", "exact": "", "prefix": "svc/"}
    found = await reads.scope_decided("o", "code-shop", **where, limit=50, ch=ch)
    assert sorted(r["memory_key"] for r in found) == ["absolute", "dir", "linked", "under"]
    assert await reads.scope_undecided_count("o", "code-shop", **where, ch=ch) == 2
    one = await reads.scope_decided(
        "o", "code-shop", path="svc/b.py", exact="svc/b.py", prefix="svc/b.py/", limit=50, ch=ch
    )
    assert [r["memory_key"] for r in one] == ["absolute"]
    root = await reads.scope_decided(
        "o", "code-shop", path="", exact="", prefix="", limit=50, ch=ch
    )
    assert sorted(r["memory_key"] for r in root) == [
        "absolute",
        "bare",
        "dir",
        "linked",
        "sibling",
        "under",
    ]
    assert len(await reads.scope_decided("o", "code-shop", **where, limit=2, ch=ch)) == 2
