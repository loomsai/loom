"""`memory.proposals` reads whether each listed proposal's stated source can still be
read: once a kind for the page, inside the caller's scope, never for a kind whose read
op refuses the caller, and never failing the listing."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.app import conversations as conversations_app
from server.knowledge.domain import assigned_source
from server.knowledge.domain.session_reach import Reach
from server.knowledge.store import conversations as conversations_store
from server.memory.api.models_proposals import MemoryProposalsInput
from server.memory.app import proposal_sources, proposals, proposals_ops
from server.memory.domain.proposal_policy import ProposalPolicy
from server.memory.store import learnings as learnings_store
from server.observability import degradations
from server.tasks.store import runs as runs_store
from tests.unit.ch_fake import Answer, RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.proposal_history import no_text_history
from tests.unit.session_reach_fakes import everyone, mine_only

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_OWN_USER = ReadFilters(scope="own_user", user_id="u", session_id=None)
_OWN_SESSION = ReadFilters(scope="own_session", user_id="u", session_id="s1")
_THREADS = "FROM loom.conversations"
_CANDIDATES = "FROM loom.learnings_queue"
_RUNS = "SELECT DISTINCT namespace, run_id FROM loom.agent_runs"
_SESSIONS = "SELECT DISTINCT session_id FROM loom.agent_runs"
_DOCUMENTS = "FROM loom.documents"
_STATEMENTS = (_THREADS, _CANDIDATES, _RUNS, _SESSIONS, _DOCUMENTS)
_KINDS = ("conversation", "learning", "run", "contrast", "document")


def _candidate(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012d}"


def _trace(kind: str, i: int) -> str:
    """The trace of source `i` of `kind`, naming ids of its own."""
    return {
        "conversation": f"conversation:t-{i}",
        "learning": f"learning:{_candidate(i)}",
        "run": f"run:r-{i}",
        "contrast": f"contrast:s-{i}-bad<s-{i}-good",
        "document": f"curated_doc://docs/{i}.md#Heading",
    }[kind]


def _rows_of(name: str, column: str) -> Answer:
    """Answers one row for every id the statement binds as `name`."""
    return lambda _sql, params: [{column: value} for value in params[name]]


def _every_source_exists(**answers: Answer) -> RecordingCH:
    """A client on which every id a statement binds exists: a thread, an ordinary
    candidate, a run, a session with a run, a live document. `answers` replaces the
    answer of a statement by its name here."""
    every: dict[str, tuple[str, Answer]] = {
        "threads": (_THREADS, _rows_of("tids", "thread_id")),
        "candidates": (
            _CANDIDATES,
            lambda _sql, p: [{"cid": c, "source_kind": "review"} for c in p["ids"]],
        ),
        "runs": (_RUNS, lambda _sql, p: [{"namespace": ns, "run_id": r} for ns, r in p["pairs"]]),
        "sessions": (_SESSIONS, _rows_of("sids", "session_id")),
        "documents": (
            _DOCUMENTS,
            lambda _sql, p: [
                {
                    "source_uri": u,
                    "version": 1,
                    "content_sha256": "",
                    "user_id": "-",
                    "revision": 1,
                    "deleted": 0,
                }
                for u in p["uris"]
            ],
        ),
    }
    ch = RecordingCH()
    for name, (needle, answer) in every.items():
        ch.on(needle, answers.get(name, answer))
    return ch


def _installed(monkeypatch: pytest.MonkeyPatch, ch: RecordingCH) -> RecordingCH:
    """`ch` as the client every source read reaches, under the ClickHouse authority."""
    monkeypatch.setattr("server.core.pg.enabled", lambda: False)
    return ch.install(monkeypatch, "server.tasks.app.run")


@pytest.fixture(autouse=True)
def reach_reads(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Session reach over every session; the namespaces of each read of it."""
    reads: list[list[str]] = []

    async def read(org: str, namespaces: list[str]) -> Reach:
        reads.append(namespaces)
        return everyone(*namespaces)

    monkeypatch.setattr(conversations_app, "session_reach", read)
    return reads


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    return _installed(monkeypatch, _every_source_exists())


async def _read(
    traces: list[str], scope: ReadFilters = WHOLE_NAMESPACE
) -> list[tuple[str, tuple[str, ...], str]]:
    read = await proposal_sources.sources("o", "n", [("derived", t) for t in traces], scope)
    assert all(source.source_class == "derived" for source in read)
    return [(source.kind, tuple(source.refs), source.state) for source in read]


async def test_each_kind_is_read_once_for_the_page(ch: RecordingCH) -> None:
    """Fails when a page of 500 rows sends a statement a row, or a second statement for
    a kind, reads a kind no row names, or binds an id twice."""
    traces = [_trace(_KINDS[i % 5], i // 5 % 20) for i in range(500)]
    read = await _read(traces)
    assert [state for _, _, state in read] == ["readable"] * 500
    assert read[3] == ("contrast", ("s-0-bad", "s-0-good"), "readable")
    assert read[4] == ("document", ("docs/0.md",), "readable")
    assert [len(ch.statements(needle)) for needle in _STATEMENTS] == [1, 1, 1, 1, 1]
    assert len(ch.calls) == 5
    # Twenty sources a kind over a hundred rows: each id is bound once, in the rows' order.
    [threads] = ch.statements(_THREADS)
    assert threads.params["tids"] == [f"t-{i}" for i in range(20)]
    assert threads.params["n"] == 20
    for statement in ch.calls:
        assert "org = {org:String}" in statement.sql and statement.params["org"] == "o"
        assert statement.params.get("ns", "n") == "n"
    [runs] = ch.statements(_RUNS)
    assert {ns for ns, _ in runs.params["pairs"]} == {"n"}

    # A kind with no row is not read, and a page with no trace reads nothing.
    ch.calls.clear()
    assert await _read([_trace("run", 1), "", "decision", "observe.record"]) == [
        ("run", ("r-1",), "readable"),
        ("manual", (), "not_recorded"),
        ("other", (), "none"),
        ("observed", (), "none"),
    ]
    assert [len(ch.statements(needle)) for needle in _STATEMENTS] == [0, 0, 1, 0, 0]
    ch.calls.clear()
    await _read(["", "  ", "myapp://x"])
    assert ch.calls == []


async def test_a_source_that_is_absent_reads_unavailable_with_no_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source no read finds is served `readable`, keeps its reference, or
    a contrast with one session found is served as the whole source."""
    sessions = [{"session_id": s} for s in ("s-1-bad", "s-1-good", "s-2-bad")]
    _installed(
        monkeypatch,
        _every_source_exists(threads=[{"thread_id": "t-1"}], sessions=sessions),
    )
    kinds = ("conversation", "conversation", "contrast", "contrast")
    traces = [_trace(kind, i) for kind, i in zip(kinds, (1, 2, 1, 2), strict=True)]
    assert await _read(traces) == [
        ("conversation", ("t-1",), "readable"),
        ("conversation", (), "unavailable"),
        ("contrast", ("s-1-bad", "s-1-good"), "readable"),
        ("contrast", (), "unavailable"),
    ]


async def test_a_memory_is_readable_where_the_caller_reads_its_namespace_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stated memory of another namespace is served `readable` to a caller
    who may not read that namespace, or whose key is not live there, when the key is read
    in the request's namespace, or when a namespace is checked or read more than once for
    the page instead of once, in one bulk read of its keys."""
    asked: list[tuple[str, str, str]] = []
    reads: list[tuple[str, str, list[str], ReadFilters]] = []

    async def _reads(org: str, namespace: str, *, op: str, transport: str) -> bool:
        assert org == "o"
        asked.append((namespace, op, transport))
        return namespace != "secret"

    async def _heads(identity: Any, keys: list[str], *, scope: ReadFilters, **_: Any) -> Any:
        reads.append((identity.namespace, identity.agent, keys, scope))
        return [SimpleNamespace(memory_key=k) for k in keys if k != "gone"]

    monkeypatch.setattr(proposal_sources, "reads_named_namespace", _reads)
    monkeypatch.setattr("server.memory.store.get_many_by_keys", _heads)
    traces = [
        "memory:team-a/deploy/window",
        "memory:team-a/gone",
        "memory:secret/plan",
        "memory:team-b/owner",
        "memory:team-a/deploy/window",
    ]
    assert await _read([*traces, "memory:team-a", "memory:/k"], _OWN_USER) == [
        ("memory", ("team-a/deploy/window",), "readable"),
        ("memory", (), "unavailable"),
        ("memory", (), "unavailable"),
        ("memory", ("team-b/owner",), "readable"),
        ("memory", ("team-a/deploy/window",), "readable"),
        ("memory", (), "none"),
        ("other", (), "none"),
    ]
    source = ("memory.proposals", "proposal_source")
    assert asked == [("team-a", *source), ("secret", *source), ("team-b", *source)]
    assert reads == [
        ("team-a", "*", ["deploy/window", "gone"], _OWN_USER),
        ("team-b", "*", ["owner"], _OWN_USER),
    ]


async def test_a_page_reads_memories_of_at_most_the_citation_checks_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one page's writers can make the listing check and read any number of
    namespaces: past the bound, a reference reads `unavailable` and its namespace is
    neither checked nor read."""
    from server.knowledge.app.citations import MAX_NAMESPACES

    asked: list[str] = []

    async def _reads(org: str, namespace: str, **_: Any) -> bool:
        asked.append(namespace)
        return True

    async def _heads(identity: Any, keys: list[str], **_: Any) -> Any:
        return [SimpleNamespace(memory_key=k) for k in keys]

    monkeypatch.setattr(proposal_sources, "reads_named_namespace", _reads)
    monkeypatch.setattr("server.memory.store.get_many_by_keys", _heads)
    names = [f"ns-{i}" for i in range(MAX_NAMESPACES + 2)]
    read = await _read([f"memory:{n}/k" for n in [*names, names[0]]])
    assert [state for _, _, state in read] == [
        *["readable"] * MAX_NAMESPACES,
        "unavailable",
        "unavailable",
        "readable",
    ]
    assert asked == names[:MAX_NAMESPACES]


@pytest.mark.parametrize("scope", [_OWN_USER, _OWN_SESSION])
async def test_a_narrowed_token_reads_no_run_learning_or_contrast(
    ch: RecordingCH, scope: ReadFilters
) -> None:
    """Fails when a token narrowed below the namespace sends a statement for a kind
    whose read op refuses it, or is served such a source as `readable`."""
    read = await _read([_trace(kind, 1) for kind in ("run", "learning", "contrast")], scope)
    assert read == [
        ("run", (), "unavailable"),
        ("learning", (), "unavailable"),
        ("contrast", (), "unavailable"),
    ]
    assert ch.calls == []

    # A document of the namespace is the one source a narrowed token reads.
    assert await _read([_trace("document", 1)], scope) == [("document", ("docs/1.md",), "readable")]
    assert [len(ch.statements(needle)) for needle in _STATEMENTS] == [0, 0, 0, 0, 1]


@pytest.mark.parametrize("scope", [_OWN_USER, _OWN_SESSION])
async def test_a_narrowed_token_reads_no_conversation(ch: RecordingCH, scope: ReadFilters) -> None:
    """Fails when a token narrowed to one user or to one session, which
    `conversation.get` refuses, sends the thread read or is served a thread."""
    assert await _read([_trace("conversation", 1)], scope) == [("conversation", (), "unavailable")]
    assert ch.statements(_THREADS) == []
    # The whole namespace reads every user's thread: no user predicate.
    await _read([_trace("conversation", 1)])
    [threads] = ch.statements(_THREADS)
    assert "user_id" not in threads.sql and "uid" not in threads.params


async def test_a_candidate_id_that_is_not_a_uuid_is_not_bound(ch: RecordingCH) -> None:
    """Fails when a `learning:` trace that names no UUID reaches the `Array(UUID)`
    parameter, which would fail the read for every row of the page."""
    assert await _read(["learning:not-a-uuid", "learning:", _trace("learning", 3)]) == [
        ("learning", (), "none"),
        ("learning", (), "none"),
        ("learning", (_candidate(3),), "readable"),
    ]
    [candidates] = ch.statements(_CANDIDATES)
    assert candidates.params["ids"] == [_candidate(3)]


async def test_a_private_candidate_is_readable_to_an_administrator_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a private candidate (a definition draft, a curator's draft) reads
    `readable` to a caller who is no administrator of the namespace."""
    held = [
        {"cid": _candidate(1), "source_kind": "curator_draft"},
        {"cid": _candidate(2), "source_kind": "review"},
    ]
    _installed(monkeypatch, _every_source_exists(candidates=held))
    traces = [_trace("learning", 1), _trace("learning", 2)]
    for admin, private in ((False, "unavailable"), (True, "readable")):

        async def _visible(_org: str, _ns: str, admin: bool = admin) -> bool:
            return admin

        monkeypatch.setattr(
            "server.memory.app.learning_access.private_candidates_visible", _visible
        )
        assert [state for _, _, state in await _read(traces)] == [private, "readable"]


async def test_a_curators_run_id_is_never_readable(ch: RecordingCH) -> None:
    """Fails when a run id of a shape the server keeps for the curator's own rows, a
    pass's or a request's, is looked up, or reads `readable`."""
    assert await _read(["run:cur-1765000000", "run:curq-1765000000", _trace("run", 2)]) == [
        ("run", (), "unavailable"),
        ("run", (), "unavailable"),
        ("run", ("r-2",), "readable"),
    ]
    [runs] = ch.statements(_RUNS)
    assert runs.params["pairs"] == [("n", "r-2")]
    # A session whose only run is a row of the curator's holds no run a contrast names.
    await _read([_trace("contrast", 1)])
    [sessions] = ch.statements(_SESSIONS)
    assert runs_store.NOT_A_CURATOR_ROW in sessions.sql


async def test_a_copy_address_is_not_looked_up(ch: RecordingCH) -> None:
    """Fails when the address of an assigned source's copy, which is admitted for one
    reader by an access list the listing does not check, is read or served."""
    copy = assigned_source.assigned_prefix("0b7e4a52-6a39-4d0c-9c1e-3f1f5a8d2e11") + "page"
    assert assigned_source.is_copy_address(copy)
    assert await _read([f"curated_doc://{copy}#Heading"]) == [("document", (), "unavailable")]
    assert ch.calls == []


async def test_long_references_are_bound_in_slices(
    ch: RecordingCH, reach_reads: list[list[str]]
) -> None:
    """Fails when a page of the longest references is bound in one parameter, which
    ClickHouse refuses past its field limit, or when a slice's answer is lost."""
    long = [f"{i:03d}" + "t" * 509 for i in range(500)]
    assert not ch_params.fits(long)
    read = await _read(
        [f"conversation:{t}" for t in long]
        + [f"contrast:{a}<{b}" for a, b in zip(long[::2], long[1::2], strict=True)]
        + [f"run:{t}" for t in long]
        + [f"curated_doc://{t}#h" for t in long]
    )
    assert {state for _, _, state in read} == {"readable"}
    for needle, name in (
        (_THREADS, "tids"),
        (_SESSIONS, "sids"),
        (_RUNS, "pairs"),
        (_DOCUMENTS, "uris"),
    ):
        bound = [s.params[name] for s in ch.statements(needle)]
        assert len(bound) > 1 and all(ch_params.fits(part) for part in bound), needle
        # Every id is asked once.
        assert len([x for part in bound for x in part]) == 500, needle
    # The conversation slices share one read of the caller's session reach.
    assert reach_reads == [["n"]]


async def test_an_unread_source_is_degraded_and_has_no_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source read that raises fails the listing, serves its rows a state
    or a reference, takes another kind's state with it, is not named in `degraded`, or
    changes an advice."""

    def _down(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("the run ledger did not answer")

    traces = [_trace("run", 1), _trace("conversation", 1), _trace("contrast", 1), ""]
    whole = _installed(monkeypatch, _every_source_exists())
    degradations.begin()
    assert await _read(traces) == [
        ("run", ("r-1",), "readable"),
        ("conversation", ("t-1",), "readable"),
        ("contrast", ("s-1-bad", "s-1-good"), "readable"),
        ("manual", (), "not_recorded"),
    ]
    assert degradations.current() == []
    assert len(whole.calls) == 3
    advised = await _advice(monkeypatch, traces)

    _installed(monkeypatch, _every_source_exists(runs=_down))
    degradations.begin()
    assert await _read(traces) == [
        ("run", (), ""),
        ("conversation", ("t-1",), "readable"),
        ("contrast", ("s-1-bad", "s-1-good"), "readable"),
        ("manual", (), "not_recorded"),
    ]
    [note] = degradations.current()
    assert note.startswith("memory.proposals: sources_unread")
    # An unread state is not `unavailable`: each advice and its reasons are those of the
    # page read whole.
    assert await _advice(monkeypatch, traces) == advised


async def _advice(
    monkeypatch: pytest.MonkeyPatch, traces: list[str]
) -> list[tuple[str, list[str]]]:
    """The advice and the reason codes `memory.proposals` answers for one pending row a
    trace, each at the pass threshold."""

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy(min_passes=2)

    async def _graded(
        _ch: Any, _org: str, _ns: str, keys: list[str], _scope: Any, **_k: Any
    ) -> Any:
        return dict.fromkeys(keys, proposals.GradedCounts(passes=2))

    rows = [
        {
            "memory_key": f"k{i}",
            "mid": _candidate(i),
            "version": 1,
            "content_sha256": "ab" * 32,
            "created": "2026-01-01 00:00:00",
            "source_trace": trace,
        }
        for i, trace in enumerate(traces)
    ]
    listing = (
        RecordingCH()
        .on("FROM loom.memory_usage_totals", [])
        .on("{pairs:Array(Tuple(UUID, UInt64))}", [])
        .on("FROM loom.knowledge_suites ", [])
        # No two keys hold one text.
        .on("groupArraySorted", [])
        .on("FROM loom.memory FINAL", rows)
    )
    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals, "graded_counts", _graded)
    no_text_history(monkeypatch)
    monkeypatch.setattr(proposals_ops, "get_client", lambda: listing)
    monkeypatch.setattr(proposals_ops, "request_scope", lambda: WHOLE_NAMESPACE)
    out = await proposals_ops.handle_memory_proposals(MemoryProposalsInput(org="o", namespace="n"))
    return [(p.advice, [r.code for r in p.advice_reasons]) for p in out.proposals]


_LIVE, _ERASED, _THEIRS_ONLY = "t-live", "t-erased", "t-theirs"
_ORDINARY, _DRAFT, _ELSEWHERE = (_candidate(i) for i in (1, 2, 3))
_STORED = (
    ddl("conversations"),
    ddl("learnings_queue"),
    ddl("agent_runs"),
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content,"
    " user_id, writer, tombstoned_at) VALUES"
    f" ('o', 'n', 'a', '{_LIVE}', 'm1', 'user', 'hello', 'u', 'w-me', NULL),"
    f" ('o', 'n', 'a', '{_LIVE}', 'm2', 'user', 'again', 'v', 'w-them', NULL),"
    f" ('o', 'n', 'a', '{_ERASED}', 'm3', 'user', 'gone', 'u', 'w-me', '2026-01-02 00:00:00'),"
    f" ('o', 'n', 'a', '{_THEIRS_ONLY}', 'm4', 'user', 'theirs', 'v', 'w-them', NULL),"
    f" ('o', 'n2', 'a', 't-elsewhere', 'm5', 'user', 'another namespace', 'u', 'w-me', NULL)",
    "INSERT INTO loom.learnings_queue (org, namespace, candidate_id, memory_key, source_kind,"
    " version) VALUES"
    f" ('o', 'n', '{_ORDINARY}', 'k1', 'review', 1),"
    f" ('o', 'n', '{_DRAFT}', 'k2', 'review', 1),"
    f" ('o', 'n', '{_DRAFT}', 'k2', 'curator_draft', 2),"
    f" ('o', 'n2', '{_ELSEWHERE}', 'k3', 'review', 1)",
    "INSERT INTO loom.agent_runs (org, namespace, agent, session_id, run_id, version) VALUES"
    " ('o', 'n', 'a', 's-run', 'r-1', 1),"
    " ('o', 'n', 'a', 's-run', 'r-1', 2),"
    # A session whose only run is a curator pass's own row.
    " ('o', 'n', 'a', 's-pass', 'cur-1765000000', 1),"
    " ('o', 'n2', 'a', 's-elsewhere', 'r-2', 1)",
)


@needs_clickhouse
async def test_the_three_statements_find_only_what_the_namespace_holds() -> None:
    """Fails when a statement, run on real rows, misses an id the namespace holds, or
    finds a tombstoned thread, a thread with no turn in the caller's session reach, a
    session whose only run is a curator pass's row, or a row of another namespace."""
    ch = LocalCH(*_STORED)
    threads = [_LIVE, _ERASED, _THEIRS_ONLY, "t-elsewhere", "t-never"]
    live = await conversations_store.live_threads("o", "n", threads, reach=everyone("n"), ch=ch)
    assert live == {_LIVE, _THEIRS_ONLY}
    # A namespace that is not the caller's and records nothing: only its own turns' threads.
    mine = mine_only("n")
    assert await conversations_store.live_threads("o", "n", threads, reach=mine, ch=ch) == {_LIVE}
    # The newest version of a candidate's row names its kind.
    candidates = [_ORDINARY, _DRAFT, _ELSEWHERE, _candidate(9)]
    assert await learnings_store.candidate_kinds("o", "n", candidates, ch=ch) == {
        _ORDINARY: "review",
        _DRAFT: "curator_draft",
    }
    sessions = ["s-run", "s-pass", "s-elsewhere", "s-never"]
    assert await runs_store.sessions_with_runs(ch, "o", "n", sessions) == {"s-run"}
