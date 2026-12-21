"""`memory.evidence`: a memory's source turns, spans and link
scope, readable on the wire so integrity can be measured without ClickHouse.

CH-free: the repository lookup and the client are faked."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from server.core import ch_params
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.app import conversations as conversations_app
from server.knowledge.domain.session_reach import Reach
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryEvidenceInput, MemoryEvidenceOutput
from server.memory.app import evidence_reads, evidence_turns
from server.memory.app import ops as _memory_ops
from server.memory.app.evidence_reads import evidence_scope, handle_memory_evidence
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.registry import ALL_OPERATIONS
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.session_reach_fakes import everyone, mine_only


def test_scope_reads_the_support_type_and_the_legacy_window() -> None:
    assert evidence_scope("extracted_from", 26, 29, 1) == "cited"
    assert evidence_scope("lexical_support", 0, 0, 2) == "lexical"
    assert evidence_scope("window", 0, 0, 20) == "window"
    # legacy whole-window links written under extracted_from: many rows,
    # zero-length spans → not a citation
    assert evidence_scope("extracted_from", 0, 0, 21) == "window"
    # a single zero-span extracted_from row is still a citation (span optional)
    assert evidence_scope("extracted_from", 0, 0, 1) == "cited"
    assert evidence_scope("source", 0, 0, 1) == "other"
    # consolidation lineage: the evidence id is a source memory id
    assert evidence_scope("derived_from", 0, 0, 5) == "derived"


def test_op_is_registered_for_viewers() -> None:
    op = next(o for o in ALL_OPERATIONS if o.name == "memory.evidence")
    assert op.required_role.name == "VIEWER"
    assert op.input_model is MemoryEvidenceInput and op.output_model is MemoryEvidenceOutput


class _FakeCH:
    def __init__(
        self,
        links: list[dict[str, Any]],
        evidence: list[dict[str, Any]],
        memories: list[dict[str, Any]] | None = None,
        conversations: list[dict[str, Any]] | None = None,
    ) -> None:
        self.links, self.evidence, self.memories = links, evidence, memories or []
        # loom.conversations of namespace `ns`: one {thread_id, msg_id, writer?} per live
        # message, written by `w-me` unless it names another writer.
        self.conversations = conversations or []
        self.calls: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(dict(params or {}))
        if "FROM loom.conversations" in sql:
            assert params is not None and "tombstoned_at IS NULL" in sql
            assert "writer IN {reach_writers:Array(String)}" in sql
            # The reach predicate (`reach_sql`) over namespace `ns`.
            in_reach = [
                c
                for c in self.conversations
                if c["thread_id"] in params["tids"]
                and (
                    "ns" in params["reach_everyone"]
                    or (
                        "ns" in params["reach_mine_ns"]
                        and c.get("writer", "w-me") in params["reach_writers"]
                    )
                )
            ]
            return [
                {
                    "thread_id": t,
                    "live_msgs": [
                        c["msg_id"]
                        for c in in_reach
                        if c["thread_id"] == t and c["msg_id"] in params["mids"]
                    ],
                }
                for t in sorted({c["thread_id"] for c in in_reach})
            ]
        if "memory_belief_sources" in sql:
            assert ("tombstoned_at IS NULL" in sql or "tomb_latest IS NULL" in sql) and params
            return self.links
        if "FROM loom.memory FINAL" in sql and "memory_id IN" in sql:
            assert params is not None
            return [m for m in self.memories if m["eid"] in params["ids"]]
        assert "memory_evidence" in sql and params is not None
        return [e for e in self.evidence if e["eid"] in params["ids"]]


class _Row:
    memory_id = "mem-1"
    value = "User's dog Max is awesome at catching frisbees mid-air."
    sensitivity = ""


@pytest.mark.asyncio
async def test_handler_pages_links_and_clips_the_span(monkeypatch: pytest.MonkeyPatch) -> None:
    content = "Melanie: Good luck! Also, Max my dog is awesome at catching frisbees mid-air."
    ch = _FakeCH(
        links=[
            {
                "eid": "e1",
                "support_type": "extracted_from",
                "char_start": 26,
                "char_end": 29,
            },
            {
                "eid": "e2",
                "support_type": "lexical_support",
                "char_start": 0,
                "char_end": 0,
            },
        ],
        evidence=[
            {
                "eid": "e1",
                "role": "user",
                "observed_at": datetime(2023, 7, 13, 9, 9),
                "content": content,
            },
            {
                "eid": "e2",
                "role": "user",
                "observed_at": datetime(2023, 7, 13, 9, 5),
                "content": "Melanie: Hey!",
            },
        ],
    )

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        assert identity.namespace == "ns" and key == "user_dog_max"
        return _Row()

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="user_dog_max", limit=1)
    )
    assert out.found and out.memory_id == "mem-1" and out.value.startswith("User's dog Max")
    # counts cover all links; the page is one item
    assert (out.cited, out.lexical, out.window) == (1, 1, 0) and out.truncated
    assert len(out.items) == 1
    it = out.items[0]
    assert it.evidence_id == "e1" and it.scope == "cited" and it.span == "Max"
    assert it.role == "user" and it.content == content
    # only the paged ids were fetched from the evidence table
    assert ch.calls[1]["ids"] == ["e1"]


@pytest.mark.asyncio
async def test_missing_key_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr(_memory_ops, "__name__", _memory_ops.__name__)  # no-op guard
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="nope")
    )
    assert out.found is False and out.items == []


class _DerivedRow:
    memory_id = "mem-d"
    value = "User keeps two dogs, Max and Bowie."
    sensitivity = ""


@pytest.mark.asyncio
async def test_derived_links_resolve_to_the_source_memories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _FakeCH(
        links=[
            {"eid": "m1", "support_type": "derived_from", "char_start": 0, "char_end": 0},
            {"eid": "m2", "support_type": "derived_from", "char_start": 0, "char_end": 0},
        ],
        evidence=[],
        memories=[
            {
                "eid": "m1",
                "memory_key": "user_dog_max",
                "value": "User has a dog named Max.",
                "observed_at": datetime(2026, 9, 1),
            },
            {
                "eid": "m2",
                "memory_key": "user_dog_bowie",
                "value": "User has a dog named Bowie.",
                "observed_at": datetime(2026, 9, 2),
            },
        ],
    )

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _DerivedRow()

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="consolidated:dogs")
    )
    assert out.found and out.derived == 2 and out.cited == 0
    assert [it.scope for it in out.items] == ["derived", "derived"]
    # A memory is no turn: no conversation to open or to say is missing.
    assert [(it.thread_id, it.recorded) for it in out.items] == [("", None), ("", None)]
    assert out.items[0].role == "memory" and out.items[0].content.startswith("[user_dog_max] ")
    # the second read went to loom.memory for the source ids, not to the evidence table
    assert ch.calls[1]["ids"] == ["m1", "m2"]


@pytest.mark.asyncio
async def test_a_high_rows_evidence_read_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import audit

    class _HighRow(_Row):
        sensitivity = "high"

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _HighRow()

    audits: list[str] = []

    async def fake_emit(event: str, **kw: Any) -> None:
        audits.append(f"{event}:{kw['subject']['memory_key']}")

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _FakeCH(links=[], evidence=[]))
    monkeypatch.setattr(audit, "emit", fake_emit)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="vault")
    )
    assert out.found and audits == ["memory.sensitive_read:vault"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sensitivity", "shape"), [("high", "audited"), ("", "")])
async def test_an_evidence_read_is_held_to_the_audited_budget_only_when_it_audits(
    monkeypatch: pytest.MonkeyPatch, sensitivity: str, shape: str
) -> None:
    from server.observability import audit

    row = _Row()
    row.sensitivity = sensitivity

    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return row

    async def fake_emit(event: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _FakeCH(links=[], evidence=[]))
    monkeypatch.setattr(audit, "emit", fake_emit)
    note_budget_shape("")
    await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="vault")
    )
    assert current_budget_shape() == shape


# --- the turn each evidence item opens ------------------------------------------------


def _turn_ch(conversations: list[dict[str, Any]], **evidence: Any) -> _FakeCH:
    """One cited link to one captured turn of session `s1`, whose metadata names `u-1`."""
    row = {
        "eid": "e1",
        "role": "user",
        "observed_at": datetime(2026, 9, 12, 10, 0),
        "content": "Fix the flaky test in ingest.",
        "ev_session": "s1",
        "turn_id": "u-1",
        **evidence,
    }
    link = {"eid": "e1", "support_type": "extracted_from", "char_start": 0, "char_end": 0}
    return _FakeCH(links=[link], evidence=[row], conversations=conversations)


async def _evidence_item(
    monkeypatch: pytest.MonkeyPatch, ch: _FakeCH, reach: Callable[[str], Reach] = everyone
) -> Any:
    async def fake_get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return _Row()

    async def fake_reach(org: str, namespaces: list[str]) -> Reach:
        assert org == "o" and namespaces == ["ns"]
        return reach(*namespaces)

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(evidence_turns, "session_reach", fake_reach)
    out = await handle_memory_evidence(
        MemoryEvidenceInput(org="o", namespace="ns", agent="a", memory_key="flaky_test")
    )
    (item,) = out.items
    return item


@pytest.mark.asyncio
async def test_evidence_item_carries_thread_and_msg(monkeypatch: pytest.MonkeyPatch) -> None:
    # The thread is the evidence row's own session_id, the turn its metadata msg_id.
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}, {"thread_id": "s1", "msg_id": "a-2"}])
    item = await _evidence_item(monkeypatch, ch)
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "u-1", True)
    assert item.content == "Fix the flaky test in ingest."
    probe = ch.calls[-1]
    assert probe["org"] == "o" and probe["ns"] == "ns"
    assert probe["tids"] == ["s1"] and probe["mids"] == ["u-1"]


@pytest.mark.asyncio
async def test_unrecorded_thread_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # Not recorded, deleted, or another session's thread: the excerpt only.
    item = await _evidence_item(monkeypatch, _turn_ch([{"thread_id": "s2", "msg_id": "u-1"}]))
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."


@pytest.mark.asyncio
async def test_tombstoned_message_keeps_thread_only(monkeypatch: pytest.MonkeyPatch) -> None:
    item = await _evidence_item(monkeypatch, _turn_ch([{"thread_id": "s1", "msg_id": "a-2"}]))
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "", True)


@pytest.mark.asyncio
async def test_n1_row_without_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    # A row an older build wrote names no turn: the thread alone, probed with no pair.
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}], turn_id="")
    item = await _evidence_item(monkeypatch, ch)
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "", True)
    assert ch.calls[-1]["mids"] == []


@pytest.mark.asyncio
async def test_sessionless_row_probes_no_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    # The identity default '-' names no conversation, even one recorded under that id, so
    # the item says nothing of one; and a reach that could not be read is no degradation
    # of an answer with no thread.
    def unread(_namespace: str) -> Reach:
        raise BackendUnavailableError("the namespace directory could not be read")

    ch = _turn_ch([{"thread_id": "-", "msg_id": "u-1"}], ev_session="-")
    degradations.begin()
    item = await _evidence_item(monkeypatch, ch, unread)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", None)
    assert not any("tids" in call for call in ch.calls)
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_unread_evidence_row_says_nothing_of_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A link whose evidence row is not served (tombstoned, or another session's under a
    # bounded token) has no session to name, so the item says none is missing.
    link = {"eid": "e1", "support_type": "extracted_from", "char_start": 0, "char_end": 0}
    item = await _evidence_item(monkeypatch, _FakeCH(links=[link], evidence=[]))
    assert (item.content, item.thread_id, item.msg_id, item.recorded) == ("", "", "", None)


@pytest.mark.asyncio
async def test_thread_outside_session_reach_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # A shared namespace that records no conversations: the caller opens only the threads
    # of turns it wrote, as conversation.get does, and an item names nothing else.
    theirs = [{"thread_id": "s1", "msg_id": "u-1", "writer": "w-them"}]
    item = await _evidence_item(monkeypatch, _turn_ch(theirs), mine_only)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."
    # One turn of the caller's own opens the thread, but not another writer's turn in it.
    mixed = [*theirs, {"thread_id": "s1", "msg_id": "a-2"}]
    item = await _evidence_item(monkeypatch, _turn_ch(mixed), mine_only)
    assert (item.thread_id, item.msg_id, item.recorded) == ("s1", "", True)


@pytest.mark.asyncio
async def test_unread_directory_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # Reach cannot be read: no item names a thread, the excerpts are still served, and
    # `degraded` says the links are missing, not that the session was never recorded.
    def unread(_namespace: str) -> Reach:
        raise BackendUnavailableError("the namespace directory could not be read")

    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}])
    degradations.begin()
    item = await _evidence_item(monkeypatch, ch, unread)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."
    assert not any("tids" in call for call in ch.calls)
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.evidence: turn_links_unread"
    ]


@pytest.mark.asyncio
async def test_failed_turn_read_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    # The turn read runs past its deadline: the excerpt is still served, no item names a
    # thread, and `degraded` says the links could not be read.
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}])
    read = ch.query_all

    async def query_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "FROM loom.conversations" in sql:
            raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)
        return await read(sql, params)

    monkeypatch.setattr(ch, "query_all", query_all)
    degradations.begin()
    item = await _evidence_item(monkeypatch, ch)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert item.content == "Fix the flaky test in ingest."
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.evidence: turn_links_unread"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "narrowed",
    [
        ReadFilters(scope="own_user", user_id="u1", session_id=None),
        ReadFilters(scope="own_session", user_id="u1", session_id="s1"),
    ],
)
async def test_narrowed_scope_no_link(
    monkeypatch: pytest.MonkeyPatch, narrowed: ReadFilters
) -> None:
    # A token bounded below the namespace gets no link, and its read reads no reach and
    # sends no probe.
    from server.memory.app import evidence_reads

    def no_reach(_namespace: str) -> Reach:
        raise AssertionError("a narrowed read reads no session reach")

    monkeypatch.setattr(evidence_reads, "request_scope", lambda: narrowed)
    ch = _turn_ch([{"thread_id": "s1", "msg_id": "u-1"}])
    item = await _evidence_item(monkeypatch, ch, no_reach)
    assert (item.thread_id, item.msg_id, item.recorded) == ("", "", False)
    assert not any("tids" in call for call in ch.calls)


@pytest.mark.asyncio
async def test_long_turn_ids_are_bound_in_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    # One session can carry every turn of a page, each id up to 200 characters: no bound
    # list outgrows one parameter, each turn is asked once, and a turn id another thread
    # holds opens no turn of the thread it was not asked of.
    long = "s" * 450
    ids = {f"{i:03d}" + "é" * 197 for i in range(200)}
    held = [{"thread_id": long, "msg_id": m} for m in [*ids, "x"]]
    ch = _FakeCH(links=[], evidence=[], conversations=[*held, {"thread_id": "s2", "msg_id": "y"}])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    turns = {long: ids, "s2": {"x"}}
    reach = everyone("ns")
    assert await conversations_app.readable_turns("o", "ns", turns, WHOLE_NAMESPACE, reach) == {
        long: ids,
        "s2": set(),
    }
    bound = [call for call in ch.calls if "tids" in call]
    assert len(bound) > 1
    assert all(ch_params.fits(call["tids"]) and ch_params.fits(call["mids"]) for call in bound)
    assert sorted(m for call in bound for m in call["mids"]) == sorted([*ids, "x"])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_key_read_serves_a_newer_conflicted_row_over_an_older_active_one() -> None:
    """Under `*` axes three identities hold `k`: an older `active` row, a newer
    `conflicted` one and the newest, `superseded`. Fails when the read prefers `active`
    to `conflicted`, which is served as well, or serves the retired row."""
    rows = ", ".join(
        f"('o', 'n', '{agent}', '-', '-', '00000000-0000-0000-0000-00000000000{n}', 'k', "
        f"'semantic', 'text {n}', '{status}', {n}, '2026-01-0{n} 00:00:00')"
        for n, agent, status in ((1, "a", "active"), (2, "b", "conflicted"), (3, "c", "superseded"))
    )
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        f"memory_key, memory_type, value, status, version, created_at) VALUES {rows}",
    )
    asked = MemoryEvidenceInput(
        org="o", namespace="n", agent="*", user_id="*", session_id="*", memory_key="k"
    )
    hit = await evidence_reads._key_head(ch, asked, WHOLE_NAMESPACE)
    assert hit is not None and hit["agent"] == "b"
