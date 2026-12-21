"""The automatic surfaces serve a memory kept for one session, branch or person only on the
request's line of work, and leave one whose tags were not read out; the explicit reads
serve every row with its scope label. The statements are checked as they are sent
(`RecordingCH`); tests/unit/test_fact_scope.py checks the predicate itself."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import serve_line
from server.memory.app.search.guidance import attach_stage
from server.memory.domain import fact_scope
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.request_repo import (
    set_request_branch,
    set_request_lineage,
    set_request_repo,
)
from server.observability import degradations
from tests.unit._search_plan import NO_DEADLINE, answered, search_plan, turns_found
from tests.unit.ch_fake import RecordingCH

REPO = "0123456789"
OWNER = "human:dana@example.com"
PERSON = fact_scope.person_tag("o", OWNER)
SAM = fact_scope.person_tag("o", "human:sam")
LINE = ServeLine(lineage="s-abc", repo=REPO, branch="feat/x", person=PERSON[7:])
BRANCH_TAGS = ["scope:branch", "branch:feat/x", f"repo:{REPO}"]


def _hit(
    key: str, tags: list[str] | None, session: str = "-", *, writer: str = "", **more: Any
) -> _MemorySearchHit:
    """A present-time memory hit whose leg read `tags`, after the guidance stage took its
    head (`writer`: the head's recorded actor)."""
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"text of {key}",
        distance=0.1,
        similarity=0.9,
        **more,
    )
    hit._row_tags = None if tags is None else tuple(tags)
    hit._row_identity = ("a", "-", session)
    attach_stage(hit, {"actor": writer} if writer else {})
    return hit


def _keys(hits: list[Any]) -> list[str]:
    return [h.memory_key if hasattr(h, "memory_key") else h["memory_key"] for h in hits]


@pytest.fixture
def on_line(monkeypatch: pytest.MonkeyPatch) -> ServeLine:
    """The request names `LINE`: its headers and its session owner."""
    set_request_repo(f"repo:{REPO}")
    set_request_lineage("S-ABC")
    set_request_branch("feat/x")
    monkeypatch.setattr(serve_line, "session_owner", lambda: OWNER)
    return LINE


async def test_current_serve_line(on_line: ServeLine) -> None:
    assert await serve_line.current_serve_line("o", "ns") == on_line
    # A branch is named only with its repository.
    set_request_repo("")
    assert (await serve_line.current_serve_line("o", "ns")).branch == ""


async def test_startup_listing_sql_has_line(
    monkeypatch: pytest.MonkeyPatch, on_line: ServeLine
) -> None:
    ch = RecordingCH(strict=False)
    ident = memory_repo.Identity(org="o", namespace="ns", agent="*")
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, line=on_line, ch=ch)
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)
    on, off = ch.calls
    assert fact_scope.in_line_sql() in on.sql
    assert fact_scope.in_line_params(on_line).items() <= on.params.items()
    assert fact_scope.in_line_sql() not in off.sql

    # Both listings of a startup pack, the pins and the recent rows, carry the line.
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    lines: list[Any] = []

    async def listing(ident: Any, **kw: Any) -> list[Any]:
        lines.append(kw.get("line"))
        return []

    monkeypatch.setattr(memory_repo, "list_by_namespace", listing)
    await handle_context_pack(
        ContextPackInput(org="o", namespace="ns", agent="a", mode="startup", top_k=5)
    )
    assert len(lines) >= 2 and set(lines) == {on_line}


def test_pack_drops_out_of_line_hits_and_cuts_to_top_k() -> None:
    found = [
        _hit("everywhere1", []),
        _hit("other_session", ["scope:session"], "s-other"),
        _hit("own_session", ["scope:session"], "s-abc"),
        _hit("other_branch", ["scope:branch", "branch:feat/y", f"repo:{REPO}"]),
        _hit("everywhere2", ["topic"]),
        _hit("own_branch", BRANCH_TAGS),
    ]
    taken = [_hit("taken_other", ["scope:person", "person:ffffffffffffffff"]), _hit("taken", [])]
    kept, kept_taken = serve_line.pack_hits(found, taken, LINE, top_k=3)
    assert _keys(kept) == ["everywhere1", "own_session", "everywhere2"]
    assert _keys(kept_taken) == ["taken"]


def _stub_pack_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every pack section but the memories fails, which leaves it out."""
    from tests.unit.checked_pack_fakes import install_pack_target

    async def dead(*_: Any, **__: Any) -> Any:
        raise RuntimeError("not in this test")

    for target in (
        "server.memory.app.working_memory.handle_working_memory_render",
        "server.memory.app.stack.handle_memory_stack",
        "server.memory.app.profile.handle_profile_render",
        "server.memory.app.procedure.handle_procedure_match",
        "server.knowledge.app.knowledge_search.handle_knowledge_search",
        "server.knowledge.app.session_search.search",
    ):
        install_pack_target(monkeypatch, target, dead)


async def test_task_pack_serves_top_k_facts_beside_a_computed_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The search serves its computed row on top of its `top_k` ranked rows, so the pack
    counts only the ranked ones: a computed row takes no fact's place."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.api.models_search import MemorySearchOutput
    from server.memory.app.context_pack import handle_context_pack

    _stub_pack_sections(monkeypatch)
    asked: list[int] = []

    async def search(inp: Any) -> MemorySearchOutput:
        asked.append(inp.top_k)
        facts = [_hit(f"fact_{i}", []) for i in range(inp.top_k)]
        return MemorySearchOutput(
            results=[_hit("derived_aggregate", [], source="computed"), *facts],
            embedding_model="fake",
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    out = await handle_context_pack(
        ContextPackInput(org="o", namespace="ns", agent="a", query="how many", top_k=5)
    )
    assert asked == [10]  # top_k and the room for the hits a pack drops
    assert [key for _, key in out._served_rows] == [
        "derived_aggregate",
        *(f"fact_{i}" for i in range(5)),
    ]


def test_pack_judges_a_hit_on_its_head_tags() -> None:
    """The head read is fresher than the leg's tags, and the label is judged on it: a pack
    drops a hit whose head is another session's row though its leg read it unscoped, and
    serves one an apply everywhere made unscoped though its leg still read the scope."""
    restored = _hit("restored", [], "s-other")
    attach_stage(restored, {"tags": ["scope:session"]})
    applied = _hit("applied", ["scope:session"], "s-other")
    attach_stage(applied, {"tags": []})
    # No leg read its tags, the head did: judged on them, not left out as unread.
    head_only = _hit("head_only", None, "s-abc")
    attach_stage(head_only, {"tags": ["scope:session"]})
    with degradations.unit():
        kept, _ = serve_line.pack_hits([restored, applied, head_only], [], LINE, top_k=5)
        assert degradations.current() == []
    assert _keys(kept) == ["applied", "head_only"]


async def test_stack_sql_has_line(monkeypatch: pytest.MonkeyPatch, on_line: ServeLine) -> None:
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    async def same_rows(_org: str, rows: list[Any]) -> tuple[list[Any], int]:
        return rows, 0

    monkeypatch.setattr(stack, "current_file_rows", same_rows)
    ch = RecordingCH(strict=False)
    input = MemoryStackInput(org="o", namespace="ns", agent="x")
    await stack._stack_pinned(ch, input, stack._StackFill(budget=4000))
    await stack._stack_recent(ch, input, stack._StackFill(budget=4000))
    reads = ch.statements("FROM loom.memory FINAL")
    assert len(reads) == 2
    for read in reads:
        assert fact_scope.in_line_sql() in read.sql
        assert fact_scope.in_line_params(on_line).items() <= read.params.items()


async def test_for_file_sql_has_line(monkeypatch: pytest.MonkeyPatch, on_line: ServeLine) -> None:
    """memory.for_file leaves the rows off the request's line out in its statement, before
    the LIMIT; a listing that serves several sessions reads on the line that names none."""
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app import for_file
    from server.memory.app.instruction_hide import NOTHING

    async def nothing_stated(*_: Any, **__: Any) -> Any:
        return NOTHING

    ch = RecordingCH(strict=False)
    monkeypatch.setattr(for_file, "get_client", lambda: ch)
    monkeypatch.setattr(for_file, "present_refs", nothing_stated)
    request = MemoryForFileInput(org="o", namespace="ns", path="src/a.py")
    await for_file.handle_memory_for_file(request)
    await for_file.listing_rows(request)
    served, listed = ch.statements("FROM loom.memory FINAL")
    for read, line in ((served, on_line), (listed, ServeLine())):
        assert f"AND {fact_scope.in_line_sql()}" in read.sql.split("ORDER BY")[0]
        assert fact_scope.in_line_params(line).items() <= read.params.items()


def test_for_file_drops_out_of_line() -> None:
    """memory.for_file serves rows as dicts, each with its tags and session id."""
    rows = [
        {"memory_key": "everywhere", "tags": [], "session_id": "-"},
        {"memory_key": "own_session", "tags": ["scope:session"], "session_id": "S-ABC"},
        {
            "memory_key": "lineage_tag",
            "tags": ["scope:session", "lineage:s-abc"],
            "session_id": "x",
        },
        {"memory_key": "other_session", "tags": ["scope:session"], "session_id": "s-other"},
        {"memory_key": "mine", "tags": ["scope:person", PERSON], "session_id": "-"},
        {"memory_key": "other_branch", "tags": ["scope:branch", "branch:main"], "session_id": "-"},
    ]
    dropped = serve_line.drop_out_of_line(rows, LINE, op="memory.for_file", surface="for_file")
    assert dropped == 2
    assert _keys(rows) == ["everywhere", "own_session", "lineage_tag", "mine"]


async def test_code_lessons_and_profile_drop_scoped() -> None:
    from server.memory.store import code_plane_reads, profile_sources

    ch = RecordingCH(strict=False)
    linked = [("n", "a", "-", "-", "k1", "11111111-1111-1111-1111-111111111111")]
    await code_plane_reads.served_excerpts("o", ["n"], linked, limit=3, ch=ch)
    assert f"AND NOT {fact_scope.SCOPED_SQL}" in ch.calls[0].sql
    assert f"AND NOT {fact_scope.SCOPED_SQL}" in profile_sources.CURRENT_FACTS


async def _loom_search(
    monkeypatch: pytest.MonkeyPatch, hits: list[_MemorySearchHit], **more: Any
) -> list[dict[str, Any]]:
    """The memory results `search.query`'s fan-out serves when the memory search answers
    `hits`, labelled on the request's line as the search labels them; every other leg
    answers nothing."""
    import server.memory.app.loom_search.fanout as fanout
    from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
    from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
    from tests.unit.checked_repo_search_fakes import install_repo_search

    async def memory_leg(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        line = await serve_line.current_serve_line(inp.org, inp.namespace)
        serve_line.mark_hits(inp.org, hits, line)
        out = MemorySearchOutput(results=hits, embedding_model="fake", reader_instructions="")
        out._settled_input = inp
        return out

    async def knowledge_leg(inp: Any, *, repo_namespace: str) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(results=[], embedding_model="fake")

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    async def conversations(*_: Any) -> Any:
        return turns_found()

    async def home(org: str, ns: str, scope: Any) -> tuple[list[str], list[str]]:
        return [ns], []

    async def every_hit(served: Any, *_: Any) -> Any:
        return served

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)
    install_repo_search(monkeypatch, knowledge_leg)
    monkeypatch.setattr(fanout, "search_profile", nothing)
    monkeypatch.setattr(fanout, "_conversation_leg", conversations)
    monkeypatch.setattr(fanout, "tracker_leg", nothing)
    monkeypatch.setattr(fanout, "served_hits", every_hit)
    monkeypatch.setattr(fanout, "request_scope", lambda: None)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", home)
    monkeypatch.setattr("server.memory.app.loom_search.answer_first.precision_floor", lambda: 0.0)
    payload, _ = await fanout.search_sections(
        await search_plan(
            org="o",
            namespace="ns",
            agent="a",
            query="which tests to skip",
            top_k=5,
            tags=[],
            kinds_first=[],
            namespace_scope="this",
            recipe="",
            bodies="excerpt",
            page="",
            explain=False,
            repo_namespace="",
            tracker_plan=None,
            **more,
        ),
        NO_DEADLINE,
    )
    return list(payload["memory"]["results"])


async def test_loom_search_include_scoped(
    monkeypatch: pytest.MonkeyPatch, on_line: ServeLine
) -> None:
    """`search.query` leaves a memory off the request's line out of its memory results,
    and serves it, labelled, when the call sets `include_scoped`."""
    # The session of `other_session` had no run: it has not ended (tests/unit/test_scope_ended.py).
    RecordingCH(strict=False).install(monkeypatch)

    def hits() -> list[_MemorySearchHit]:
        return [
            _hit("own_session", ["scope:session"], "s-abc"),
            _hit("other_session", ["scope:session"], "s-other", created_at="2026-12-12T09:00"),
            # A document chunk holds no scope: it stays.
            _hit("chunk:doc#1", None, source="chunk"),
        ]

    served = await _loom_search(monkeypatch, hits())
    assert _keys(served) == ["own_session", "chunk:doc#1"]
    assert served[0]["fact_scope_label"] == "(this session only)"
    asked = await _loom_search(monkeypatch, hits(), include_scoped=True)
    assert _keys(asked) == ["own_session", "other_session", "chunk:doc#1"]
    assert asked[1]["fact_scope_label"] == "(applies to: session of 12 Dec)"


def test_search_query_hands_include_scoped_to_the_fanout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`POST /v1/search.query` passes `include_scoped` to the fan-out, false unless sent."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.auth.fanout import Fanout
    from server.memory.app.loom_search import handler
    from server.settings import settings
    from server.transport.http import build_router

    calls: list[dict[str, Any]] = []

    async def sections(plan: Any, deadline: Any) -> Any:
        calls.append(plan.input.model_dump())
        return answered({name: {"results": []} for name in ("memory", "knowledge", "profile")})

    async def fan(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=("ns",), cap=32)

    monkeypatch.setattr(handler, "search_sections", sections)
    monkeypatch.setattr("server.auth.fanout.resolve_fanout", fan)
    monkeypatch.setattr(settings, "auth_required", False)
    app = FastAPI()
    app.include_router(build_router())
    client = TestClient(app)
    for body in ({}, {"include_scoped": True}):
        r = client.post(
            "/v1/search.query", json={"org": "o", "namespace": "ns", "query": "q", **body}
        )
        assert r.status_code == 200, r.text
    assert [c["include_scoped"] for c in calls] == [False, True]


def test_memory_search_keeps_and_labels() -> None:
    """memory.search is an explicit read: every hit stays and a scoped one carries the label
    a printed line shows, on the request's line or off it."""
    hits = [
        _hit("everywhere", []),
        _hit("own_session", ["scope:session"], "s-abc"),
        _hit("other_session", ["scope:session"], "s-other", created_at="2026-12-12T09:00:00"),
        _hit("own_branch", BRANCH_TAGS),
        _hit("mine", ["scope:person", PERSON]),
        _hit("theirs", ["scope:person", SAM], writer="human:sam"),
        # Its last writer is not its person: a teammate revised it.
        _hit("revised", ["scope:person", SAM], writer="human:lee"),
        # No head was read: the writer is unknown.
        _hit("unread_head", ["scope:person", SAM]),
    ]
    serve_line.mark_hits("o", hits, LINE)
    assert [h.fact_scope_label for h in hits] == [
        "",
        "(this session only)",
        "(applies to: session of 12 Dec)",
        "(branch feat/x only)",
        "(applies to you)",
        "(applies to sam)",
        "(applies to one person)",
        "(applies to one person)",
    ]
    wire = hits[1].model_dump()
    assert (wire["fact_scope"], wire["fact_scope_label"]) == ("session", "(this session only)")
    # An everywhere hit's wire carries none of the three fields.
    assert not {"fact_scope", "fact_branch", "fact_scope_label"} & set(hits[0].model_dump())


def test_label_is_judged_on_the_tags_the_scope_came_from() -> None:
    """A hit whose leg read no tags takes its scope from the head read, and its label is
    judged on those tags, never on the wire `tags` (empty unless asked for): another
    session's row reads as such."""
    hit = _hit("other_session", None, "s-other", created_at="2026-12-12T09:00:00")
    attach_stage(hit, {"tags": ["scope:session"]})
    serve_line.mark_hits("o", [hit], LINE)
    assert not hit.tags
    assert (hit.fact_scope, hit.fact_scope_label) == (
        "session",
        "(applies to: session of 12 Dec)",
    )


def test_a_line_prints_the_label_of_the_tags_it_was_served_on() -> None:
    """A pack's line is labelled from the tags its line was judged on, never the wire
    `tags`: right after an apply everywhere whose ClickHouse copy lags, the head reads
    unscoped while the leg's and the wire tags still hold `scope:session`, and the line
    prints no label."""
    applied = _hit("applied", ["scope:session"], "s-abc")
    attach_stage(applied, {"tags": []})
    applied.tags = ["scope:session"]
    kept = _hit("kept", ["scope:session"], "s-abc")
    serve_line.mark_hits("o", [applied, kept], LINE)
    assert serve_line.on_line(applied, LINE)
    assert serve_line.printed_scope_label(applied) == ""
    assert serve_line.printed_scope_label(kept) == "(this session only)"


def _procedure_row(key: str, session: str, tags: list[str]) -> Any:
    from datetime import datetime

    return memory_repo.MemoryRow(
        memory_id=f"id-{key}",
        org="o",
        namespace="ns",
        agent="a",
        user_id="-",
        session_id=session,
        memory_key=key,
        memory_type="procedural",
        value={"steps": ["build", "ship"], "situation": "release"},
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 9, 1),
        expires_at=None,
        tags=tags,
    )


async def test_procedure_match_on_a_line_leaves_out_procedures_off_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """procedure.match called with a pack's or the stack's line leaves out a procedure kept
    for another session, or for a branch that merged since it was written, judged on the
    row read for its body; called alone it matches every one."""
    from dataclasses import replace
    from datetime import datetime
    from types import SimpleNamespace

    from server.memory.api.models_procedure import ProcedureMatchInput
    from server.memory.app.procedure import handle_procedure_match

    rows = {
        "own": _procedure_row("own", "s-abc", ["procedure", "scope:session"]),
        "other": _procedure_row("other", "s-other", ["procedure", "scope:session"]),
        "plain": _procedure_row("plain", "-", ["procedure"]),
        "branch": _procedure_row("branch", "-", ["procedure", *BRANCH_TAGS]),
    }

    async def search(_inp: Any) -> Any:
        hits = [SimpleNamespace(namespace="ns", memory_key=k, similarity=0.9) for k in rows]
        return SimpleNamespace(results=hits)

    async def by_keys(_identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [rows[k] for k in keys]

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr(memory_repo, "get_many_by_keys", by_keys)
    request = ProcedureMatchInput(org="o", namespace="ns", situation="release")
    matched = await handle_procedure_match(request)
    assert [m.memory_key for m in matched.matches] == ["own", "other", "plain", "branch"]
    request._serve_line = LINE
    matched = await handle_procedure_match(request)
    assert [m.memory_key for m in matched.matches] == ["own", "plain", "branch"]
    request._serve_line = replace(LINE, branch_merged_at=datetime(2026, 10, 1))
    matched = await handle_procedure_match(request)
    assert [m.memory_key for m in matched.matches] == ["own", "plain"]


def _lines_asked(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The line each procedure.match call is made for; every call matches nothing."""
    from server.memory.api.models_procedure import ProcedureMatchOutput

    asked: list[Any] = []

    async def match(inp: Any) -> ProcedureMatchOutput:
        asked.append(inp._serve_line)
        return ProcedureMatchOutput(matches=[])

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", match)
    return asked


async def test_pack_procedures_match_on_the_request_line(
    monkeypatch: pytest.MonkeyPatch, on_line: ServeLine
) -> None:
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    asked = _lines_asked(monkeypatch)
    await handle_context_pack(
        ContextPackInput(
            org="o",
            namespace="ns",
            agent="a",
            query="ship the release",
            situation="release",
            only_sections=["procedures"],
        )
    )
    assert asked == [on_line]


async def test_stack_procedures_match_on_the_request_line(
    monkeypatch: pytest.MonkeyPatch, on_line: ServeLine
) -> None:
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    asked = _lines_asked(monkeypatch)
    input = MemoryStackInput(org="o", namespace="ns", agent="a", seed_query="release")
    await stack._stack_procedures(input, stack._StackFill(budget=1000))
    assert asked == [on_line]


def _selected(row: dict[str, Any]) -> Any:
    """The score listing's answer: `row` with only the columns its statement selects."""

    def answer(sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        head = sql.split("SELECT", 1)[1].split("FROM loom.memory", 1)[0]
        names = {column.rsplit(" AS ", 1)[-1].strip() for column in head.split(",")}
        return [{k: v for k, v in row.items() if k in names}]

    return answer


async def test_list_and_get_label_person_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query
    from server.memory.app.get_output import row_output
    from server.memory.store.rows import MemoryRow

    monkeypatch.setattr(serve_line, "session_owner", lambda: OWNER)

    def row(tags: list[str], actor: str = "human:dana") -> MemoryRow:
        from datetime import datetime

        return MemoryRow(
            org="o",
            namespace="ns",
            agent="a",
            user_id="-",
            session_id="-",
            memory_key="k",
            memory_type="preference",
            value="v",
            confidence=1,
            version=1,
            pinned=False,
            expires_at=None,
            created_at=datetime(2026, 12, 1),
            memory_id="11111111-1111-1111-1111-111111111111",
            tags=tags,
            actor=actor,
        )

    def got(r: MemoryRow) -> dict[str, Any]:
        out = row_output(r, sha="a" * 64, canonical_key=None, duplicate_of="", superseded_by="")
        return out.model_dump()

    async def no_refs(*_: Any) -> dict[str, Any]:
        return {}

    async def listed(r: MemoryRow) -> dict[str, Any]:
        """The entry `sort_by: "score"` serves for the row, read through its statement."""
        stored = {**r.__dict__, "value": '"v"'}
        ch = RecordingCH(strict=False).on("value_preview AS value", _selected(stored))
        monkeypatch.setattr(query, "get_client", lambda: ch)
        monkeypatch.setattr(query, "_instruction_refs", no_refs)
        out = await query._list_by_score(
            MemoryListInput(org="o", namespace="ns", agent="*", sort_by="score"),
            None,
            {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
            {"ref_states": None, "id_prefix": ""},
        )
        return out.entries[0].model_dump()

    async def read_got(r: MemoryRow) -> dict[str, Any]:
        return got(r)

    mine, theirs = ["scope:person", PERSON], ["scope:person", SAM]
    for read in (read_got, listed):
        assert (await read(row(mine)))["fact_scope_label"] == "(applies to you)"
        assert (await read(row(theirs, "human:sam")))["fact_scope_label"] == "(applies to sam)"
        # A teammate's revision records them as the writer: the label names nobody.
        revised = await read(row(theirs, "human:lee"))
        assert revised["fact_scope_label"] == "(applies to one person)"
        session = await read(row(["scope:session"]))
        assert session["fact_scope"] == "session" and "fact_scope_label" not in session
        assert not {"fact_scope", "fact_branch", "fact_scope_label"} & set(await read(row([])))


async def test_point_read_stamps_only_the_hits_own_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """One key is often live under several writers. The `include_tags` read stamps a hit
    with its own writer's tags, and a hit that names no writer only when every live row of
    its key holds the same tags; else its tags stay unread and a pack leaves it out."""
    from types import SimpleNamespace

    from server.memory.app import search_tag_filter
    from server.memory.app.search import payload

    def row(session: str, key: str, tags: list[str], agent: str = "a") -> dict[str, Any]:
        ident = {"agent": agent, "user_id": "-", "session_id": session}
        return {"namespace": "ns", "memory_key": key, "tags": tags, **ident}

    ch = RecordingCH().on(
        "FROM loom.memory_embeddings FINAL",
        [
            row("s-abc", "k", []),
            row("s-other", "k", ["scope:session"]),
            row("s-1", "same", ["topic"]),
            row("s-2", "same", ["topic"], agent="b"),
        ],
    )
    monkeypatch.setattr(search_tag_filter, "get_client", lambda: ch)
    own, nameless, same = _hit("k", None, "s-other"), _hit("k", None), _hit("same", None)
    nameless._row_identity = same._row_identity = None
    work: dict[str, int] = {}
    request = SimpleNamespace(org="o", namespace="ns", include_tags=True)
    await payload._fill_hit_tags([own, nameless, same], request, ["ns"], work=work)
    (read,) = ch.calls
    assert "GROUP BY namespace, agent, user_id, session_id, memory_key" in read.sql
    assert (own._row_tags, nameless._row_tags, same._row_tags) == (
        ("scope:session",),
        None,
        ("topic",),
    )
    assert work == {"tags_unread": 1}
    kept, _ = serve_line.pack_hits([own, nameless, same], [], LINE, top_k=5)
    assert _keys(kept) == ["same"]


async def test_stack_entries_carry_their_scope_label(
    monkeypatch: pytest.MonkeyPatch, on_line: ServeLine
) -> None:
    """A pinned or recent stack entry carries the label of its row's scope, which the
    pack's `memory_stack` section prints as the memories section does."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    async def same_rows(_org: str, rows: list[Any]) -> tuple[list[Any], int]:
        return rows, 0

    async def no_guidance(
        _org: str, rows: list[Any]
    ) -> tuple[list[Any], list[Any], list[Any], list[Any]]:
        return [None] * len(rows), [None] * len(rows), [None] * len(rows), [None] * len(rows)

    def stored(key: str, tags: list[str]) -> dict[str, Any]:
        ident = {"memory_id": f"id-{key}", "session_id": "s-abc"}
        return {"memory_key": key, "value": '"text"', "tags": tags, **ident}

    monkeypatch.setattr(stack, "current_file_rows", same_rows)
    monkeypatch.setattr(stack, "recall_guidance_with_events", no_guidance)
    ch = (
        RecordingCH(strict=False)
        .on("AND pinned = 1", [stored("pin", ["scope:session"])])
        .on("AND pinned = 0", [stored("recent", BRANCH_TAGS), stored("plain", [])])
    )
    input = MemoryStackInput(org="o", namespace="ns", agent="x")
    fill = stack._StackFill(budget=4000)
    await stack._stack_pinned(ch, input, fill)
    await stack._stack_recent(ch, input, fill)
    assert [(e.memory_key, e._scope_label) for e in fill.entries] == [
        ("pin", "(this session only)"),
        ("recent", "(branch feat/x only)"),
        ("plain", ""),
    ]


def test_pack_prints_the_scope_of_stack_entries_and_taken_up_pins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `memory_stack` section and a taken-up namespace's pins print a scoped row's
    label, as the memories section does."""
    from tests.unit.test_context_pack_other_namespaces import _World
    from tests.unit.test_context_pack_out_of_date import _memory, _pin, _stack

    world = _World(monkeypatch)
    pin = _pin("port", "Use port 8081 for now.", actor="human:me", event=None)
    pin._scope_label = "(this session only)"
    _stack(monkeypatch, pin)
    world.take_up("team", rows=[_memory("team", "rules/flag", "Flag stays on.", tags=BRANCH_TAGS)])
    out = world.pack()
    assert out.sections["memory_stack"] == (
        "- [pinned/port by=human:me] (this session only) Use port 8081 for now."
    )
    assert out.sections["other_namespaces"].endswith(
        "- [memory:team/rules/flag by=human:lee date=2026-01-01] (branch feat/x only)"
        " Flag stays on."
    )


def test_unknown_tags_drop_with_partial() -> None:
    """A memory hit whose tags were not read is never served on an automatic surface, even
    with the [] wire `tags` a failed `include_tags` read leaves."""
    hits = [_hit("unread", None), _hit("everywhere", [])]
    hits[0].tags = []
    with degradations.unit():
        dropped = serve_line.drop_out_of_line(hits, LINE, op="context.pack", surface="context_pack")
        assert degradations.current() == [
            "context.pack: fact_scope_unverified (1 hit(s) without tags)"
        ]
    assert dropped == 1 and _keys(hits) == ["everywhere"]


def test_a_memory_left_off_its_line_is_counted_at_the_fact_scope_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `loom.memory.drops` stage of a memory left off its line is renamed,
    or a serving path stops counting it: a query on the counter reads that label."""
    from server.memory.app import procedure

    counted: list[tuple[str, str, int]] = []

    def record(*, stage: str, reason: str, n: int = 1) -> None:
        counted.append((stage, reason, n))

    monkeypatch.setattr(serve_line, "record_memory_drop", record)
    monkeypatch.setattr(procedure, "record_memory_drop", record)
    rows = [{"memory_key": "other_session", "tags": ["scope:session"], "session_id": "s-other"}]
    serve_line.drop_out_of_line(rows, LINE, op="memory.for_file", surface="for_file")
    other = _procedure_row("other", "s-other", ["procedure", "scope:session"])
    assert procedure._on_line({("ns", "other"): other}, LINE) == {}
    assert counted == [("fact_scope", "for_file", 1), ("fact_scope", "procedures", 1)]


@pytest.fixture
def list_reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    from server.memory.app.query import reset_list_counts_cache

    reset_list_counts_cache()
    seen: dict[str, list[dict[str, Any]]] = {"list": [], "count": []}

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        seen["list"].append(kw)
        return []

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        seen["count"].append(kw)
        return 0

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    return seen


async def test_applies_reaches_list_and_count(list_reads: dict[str, list[dict[str, Any]]]) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list, _memory_id_filter

    await _handle_memory_list(MemoryListInput(org="o", namespace="ns", agent="*", applies="branch"))
    assert [c["applies"] for c in list_reads["list"]] == ["branch"]
    assert [c["applies"] for c in list_reads["count"]] == ["branch", "branch"], "total and today"

    # The store's list and count both take the filter as the handler hands it over.
    ids = await _memory_id_filter(
        MemoryListInput(org="o", namespace="ns", agent="*", applies="branch")
    )
    assert ids is not None
    ch = RecordingCH(strict=False)
    ident = memory_repo.Identity(org="o", namespace="ns", agent="*")
    await memory_repo.reads.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **ids)
    await memory_repo.reads.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **ids)
    assert len(ch.calls) == 2
    for call in ch.calls:
        assert fact_scope.applies_sql("branch") in call.sql


async def test_applies_in_count_key(list_reads: dict[str, list[dict[str, Any]]]) -> None:
    """A count remembered for one scope filter is not served for another."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    for applies in ("", "session", "session", "person"):
        await _handle_memory_list(
            MemoryListInput(org="o", namespace="ns", agent="*", applies=applies)  # type: ignore[arg-type]
        )
    # Total and today once per distinct filter: the repeat is remembered.
    assert [c["applies"] for c in list_reads["count"]] == [
        "",
        "",
        "session",
        "session",
        "person",
        "person",
    ]


async def test_applies_ended_counts_not_remembered(
    monkeypatch: pytest.MonkeyPatch, list_reads: dict[str, list[dict[str, Any]]]
) -> None:
    """What has ended moves with time, not with the namespace version: an ended list reads
    and counts again on every read, even one that knows the version, and hands the
    resolved lineages and branches to both reads."""
    from datetime import datetime

    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import scope_ended
    from server.memory.app.query import _handle_memory_list

    merged = [(f"repo:{REPO}", "branch:feat/x", datetime(2026, 12, 10, 12, 0))]

    async def ended_filter(org: str, ns: str) -> tuple[list[str], list[Any]]:
        return ["s-old"], merged

    monkeypatch.setattr(scope_ended, "ended_filter", ended_filter)
    first = await _handle_memory_list(
        MemoryListInput(org="o", namespace="ns", agent="*", applies="ended")
    )
    known = first.namespace_version
    assert known == "4200"
    again = await _handle_memory_list(
        MemoryListInput(org="o", namespace="ns", agent="*", applies="ended", known_version=known)
    )
    assert not again.unchanged
    assert len(list_reads["list"]) == 2
    assert len(list_reads["count"]) == 4, "total and today, on both reads"
    for call in list_reads["list"] + list_reads["count"]:
        assert (call["applies"], call["ended_lineages"], call["merged"]) == (
            "ended",
            ["s-old"],
            merged,
        )
    # Any other list that knows the version learns that nothing moved, and reads nothing.
    other = await _handle_memory_list(
        MemoryListInput(org="o", namespace="ns", agent="*", applies="branch", known_version=known)
    )
    assert other.unchanged and len(list_reads["list"]) == 2


def test_applies_sql_by_precedence() -> None:
    assert fact_scope.applies_sql("person") == (
        "(has(tags, 'scope:person') AND NOT hasAny(tags, ['scope:session', 'scope:branch']))"
    )


def test_no_line_serves_no_session_or_branch_row() -> None:
    rows = [
        {"memory_key": "session", "tags": ["scope:session"], "session_id": ""},
        {"memory_key": "branch", "tags": BRANCH_TAGS, "session_id": ""},
        {"memory_key": "everywhere", "tags": [], "session_id": ""},
    ]
    serve_line.drop_out_of_line(rows, ServeLine(), op="memory.for_file", surface="for_file")
    assert _keys(rows) == ["everywhere"]
