"""memory.provenance offers a live transcript link, and its title, only for a conversation
that is still retained where the caller's read scope and session reach read it: a deleted
or erased thread's tombstoned rows count for nothing. It names the kind of a source as
`memory.proposals` does: one classifier reads the trace for both."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.app import conversations as conversations_app
from server.knowledge.domain.session_reach import Reach
from server.memory.api.models_lifecycle import MemoryProvenanceInput
from server.memory.app import evidence_reads as evidence_reads
from server.memory.app import proposal_sources
from server.observability import degradations
from tests.unit.session_reach_fakes import everyone, mine_only

_CANDIDATE = "0b7e4a52-6a39-4d0c-9c1e-3f1f5a8d2e11"
# One trace a row of the classifier's table, with the kind both ops answer for it.
_TRACES = {
    "": "manual",
    "conversation:t-1": "conversation",
    f"learning:{_CANDIDATE}": "learning",
    "run:r-1": "run",
    "contrast:s-bad<s-good": "contrast",
    "curated_doc://team/runbook.md#Deploys": "document",
    "extract:batch-4": "extracted",
    "pipeline:set_from_messages": "extracted",
    "observe.record": "observed",
    "consolidate.dense": "consolidated",
    "memory.consolidate": "consolidated",
    "profile.fold:preferences": "consolidated",
    "myapp://finding/detected": "app",
    "memory:team-a/deploy/window": "memory",
    "decision": "other",
}


class _CH:
    """Answers the thread read with the live threads in reach alone, and every other read
    with nothing. `live` threads hold a turn the caller wrote; `theirs` hold only another
    member's turns, read only where the caller reads every session."""

    def __init__(self, live: tuple[str, ...] = (), theirs: tuple[str, ...] = ()) -> None:
        self.live, self.theirs = live, theirs
        self.sql: list[str] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.sql.append(sql)
        if "FROM loom.conversation_threads" in sql:
            return {"title": "the chat"}
        return None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sql.append(sql)
        if "FROM loom.conversations" in sql:
            assert "tombstoned_at IS NULL" in sql and "{reach_writers:Array(String)}" in sql
            every = "n" in params["reach_everyone"]
            return [
                {"thread_id": t}
                for t in params["tids"]
                if t in self.live or (every and t in self.theirs)
            ]
        return []


@pytest.fixture
def provenance(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs memory.provenance for a row with `trace` on `ch` under `scope`."""

    async def read(
        ch: _CH,
        trace: str,
        scope: ReadFilters = WHOLE_NAMESPACE,
        reach: Callable[[str], Reach] = everyone,
        **row: Any,
    ) -> Any:
        async def _row(*_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(source_trace=trace, source_resource_id="", **row)

        async def _reach(org: str, namespaces: list[str]) -> Reach:
            return reach(*namespaces)

        monkeypatch.setattr(conversations_app, "session_reach", _reach)
        monkeypatch.setattr("server.memory.store.get_by_key", _row)
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr("server.tasks.app.run.get_client", lambda: ch)
        monkeypatch.setattr("server.core.pg.enabled", lambda: False)
        monkeypatch.setattr(evidence_reads, "request_scope", lambda: scope)
        return await evidence_reads.handle_memory_provenance(
            MemoryProvenanceInput(org="o", namespace="n", agent="a", memory_key="k")
        )

    return read


async def test_an_erased_thread_is_not_live_and_withholds_its_title(provenance: Any) -> None:
    ch = _CH()
    out = await provenance(ch, "conversation:t-1")
    assert out.found and out.source_kind == "conversation" and out.thread_id == "t-1"
    assert out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversation_threads" in sql for sql in ch.sql)

    out = await provenance(_CH(live=("t-1",)), "conversation:t-1")
    assert out.thread_exists is True and out.thread_title == "the chat"


@pytest.mark.parametrize(
    "scope",
    [
        ReadFilters(scope="own_user", user_id="u", session_id=None),
        ReadFilters(scope="own_session", user_id="u", session_id="s1"),
    ],
)
async def test_a_thread_outside_the_callers_read_scope_is_not_live(
    provenance: Any, scope: ReadFilters
) -> None:
    """Fails when the transcript link of a conversation is live for a token narrowed to
    one user or to one session, which `conversation.get` refuses, or when such a token
    sends the thread read."""
    ch = _CH(live=("t-1",))
    out = await provenance(ch, "conversation:t-1", scope)
    assert out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversations" in sql for sql in ch.sql)


async def test_a_thread_outside_the_callers_session_reach_is_not_live(provenance: Any) -> None:
    """Fails when the transcript link, or the title, of a conversation is served to a
    caller whose session reach holds none of its turns, which `conversation.get` answers
    as missing, or when an unread namespace directory fails the read, makes it live or
    goes unnoted in `degraded`."""
    out = await provenance(_CH(theirs=("t-1",)), "conversation:t-1", reach=mine_only)
    assert out.found and out.thread_exists is False and out.thread_title == ""
    out = await provenance(_CH(theirs=("t-1",)), "conversation:t-1")
    assert out.thread_exists is True and out.thread_title == "the chat"

    def unread(_namespace: str) -> Reach:
        raise BackendUnavailableError("the namespace directory could not be read")

    ch = _CH(live=("t-1",))
    degradations.begin()
    out = await provenance(ch, "conversation:t-1", reach=unread)
    assert out.found and out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversations" in sql for sql in ch.sql)
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.provenance: thread_unread"
    ]


class _SlowTurns(_CH):
    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        if "FROM loom.conversations" in sql:
            raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)
        return await super().query_all(sql, params)


class _SlowTitle(_CH):
    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        if "FROM loom.conversation_threads" in sql:
            raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)
        return await super().query_one(sql, params)


@pytest.mark.parametrize("slow", [_SlowTurns, _SlowTitle])
async def test_a_failed_thread_read_is_noted_and_not_live(provenance: Any, slow: type[_CH]) -> None:
    """Fails when a read of the thread's turns or of its title that runs past its
    deadline fails `memory.provenance`, makes the link live or goes unnoted in
    `degraded`: the rest of the answer is served."""
    degradations.begin()
    out = await provenance(slow(live=("t-1",)), "conversation:t-1")
    assert out.found and out.source_kind == "conversation" and out.thread_id == "t-1"
    assert out.thread_exists is False and out.thread_title == ""
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.provenance: thread_unread"
    ]


async def test_provenance_and_the_listing_answer_the_same_kind(provenance: Any) -> None:
    """Fails when `memory.provenance` or `memory.proposals` holds a mapping of its own
    from a trace to a kind: the two would name one source differently."""
    for trace, kind in _TRACES.items():
        ch = _CH()
        served = await provenance(ch, trace)
        [listed] = await proposal_sources.sources("o", "n", [("", trace)], WHOLE_NAMESPACE)
        assert (served.source_kind, listed.kind) == (kind, kind), trace
    labels = {
        "": "Added manually",
        "run:r-1": "From a run",
        "myapp://finding/detected": "myapp · finding/detected",
        "memory:team-a/deploy/window": "From team-a · deploy/window",
        "decision": "decision",
    }
    for trace, label in labels.items():
        assert (await provenance(_CH(), trace)).source_label == label


_SOURCE_ID = "6f1c2a9e-0d4b-4e8a-9b7c-2a1d3e4f5a6b"


async def test_a_copy_names_the_namespace_and_key_it_was_copied_from(
    provenance: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespace, id and key a copy's lineage stores are not served to a
    reader of the source namespace, or when the label claims the copy for the live
    version: a later write to the key keeps the lineage under its own trace."""
    asked: list[tuple[str, str, str]] = []

    async def _source(memory_id: str, *, org: str, namespace: str, **_: Any) -> Any:
        asked.append((org, namespace, memory_id))
        return SimpleNamespace(memory_key="release-process")

    monkeypatch.setattr("server.memory.store.get_by_id", _source)
    lineage = {
        "cross_promoted_from_namespace": "team-a",
        "cross_promoted_from_memory_id": _SOURCE_ID,
    }
    out = await provenance(_CH(), "", **lineage)
    assert out.source_kind == "manual" and out.source_label == "Added manually"
    assert (out.copied_from_namespace, out.copied_from_memory_id, out.copied_from_key) == (
        "team-a",
        _SOURCE_ID,
        "release-process",
    )
    assert asked == [("o", "team-a", _SOURCE_ID)]

    rewritten = await provenance(_CH(), "conversation:t-1", **lineage)
    assert rewritten.source_label == "From a conversation"
    assert rewritten.copied_from_namespace == "team-a"

    plain = await provenance(_CH(), "")
    assert plain.source_label == "Added manually" and plain.copied_from_namespace == ""
    assert len(asked) == 2


async def test_a_copys_source_is_named_only_to_a_reader_of_its_namespace(
    provenance: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy's source namespace, its id or its key is served to a caller who may
    not read that namespace: a restricted namespace is answered to anyone else as a name
    that does not exist. A `memory:` trace is the writer's own text, served as written, so
    its label is read from that text with no check."""
    checked: list[tuple[str, str, str]] = []

    async def _reads(org: str, namespace: str, *, op: str, transport: str) -> bool:
        checked.append((namespace, op, transport))
        return False

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the source was read")

    monkeypatch.setattr(evidence_reads, "reads_named_namespace", _reads)
    monkeypatch.setattr("server.memory.store.get_by_id", _never)
    out = await provenance(
        _CH(),
        "memory:secret/plan",
        cross_promoted_from_namespace="restricted",
        cross_promoted_from_memory_id=_SOURCE_ID,
    )
    assert out.source_kind == "memory" and out.source_label == "From secret · plan"
    assert (out.copied_from_namespace, out.copied_from_memory_id, out.copied_from_key) == (
        "",
        "",
        "",
    )
    assert checked == [("restricted", "memory.provenance", "provenance")]


async def test_a_failed_read_of_a_copys_source_is_noted_and_names_nothing(
    provenance: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of a copy's source that runs past its deadline fails
    `memory.provenance`, names the source or goes unnoted in `degraded`: the rest of the
    answer is served."""

    async def _slow(*_a: Any, **_k: Any) -> Any:
        raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)

    monkeypatch.setattr("server.memory.store.get_by_id", _slow)
    degradations.begin()
    out = await provenance(
        _CH(live=("t-1",)),
        "conversation:t-1",
        cross_promoted_from_namespace="team-a",
        cross_promoted_from_memory_id=_SOURCE_ID,
    )
    assert out.found and out.thread_exists is True and out.source_label == "From a conversation"
    assert (out.copied_from_namespace, out.copied_from_memory_id, out.copied_from_key) == (
        "",
        "",
        "",
    )
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.provenance: copied_unread"
    ]
