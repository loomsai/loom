"""An extraction skips a fact whose value its writer deleted and writes the rest.

The refusal policy is a stand-in that answers as `loom.memory_refusals` does, and the
write is `memory.bulk_set` stubbed to record its entries.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ValidationError
from server.memory.api.models_bulk import (
    BLACKLISTED,
    MemoryBulkSetOutput,
    MemorySetFromMessagesInput,
    _BulkSetResult,
)
from server.memory.app import pipeline
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain.refusals import fingerprint
from server.memory.store import refusals

pytestmark = pytest.mark.deleted_value_check

DELETED = "The retired phrase is copper lark"
TEA = ("user_tea", "User drinks green tea.")


class DeletedValues:
    """The refusal policy of one scope: the fingerprints its deletions left, and the
    (scope_type, scope_value) of each unfinished erasure in the organization."""

    def __init__(self, *values: Any, erasures: Sequence[tuple[str, str]] = ()) -> None:
        self.patterns = {p for value in values for p in fingerprint(value)}
        self.erasures = list(erasures)
        self.reads = 0

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        if "memory_refusals" not in sql:
            return []
        params = params or {}
        if "SELECT DISTINCT" in sql:
            self.reads += 1
            units = {u for kind, u, _ in self.patterns if kind == "literal" and u <= params["max"]}
            return [
                {"units": u, "erasure_type": "", "erasure_value": ""} for u in sorted(units)
            ] + [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in self.erasures]
        return [{"found": 1}] if self.patterns.intersection(params["candidates"]) else []


class _Write:
    """`memory.bulk_set`, recording the keys of each call; `blacklisted` names the keys it
    refuses."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.blacklisted: set[str] = set()

    async def __call__(self, bulk_input: Any, **_kw: Any) -> MemoryBulkSetOutput:
        keys = [e.memory_key for e in bulk_input.entries]
        self.calls.append(keys)
        return MemoryBulkSetOutput(
            written=[
                _BulkSetResult(memory_key=k, version=0, conflict_verdict=BLACKLISTED)
                if k in self.blacklisted
                else _BulkSetResult(memory_key=k, version=1)
                for k in keys
            ]
        )


@pytest.fixture
def write(monkeypatch: pytest.MonkeyPatch) -> _Write:
    stub = _Write()
    monkeypatch.setattr("server.memory.app.bulk_set.handle_memory_bulk_set", stub)
    return stub


def _policy(
    monkeypatch: pytest.MonkeyPatch, *values: Any, erasures: Sequence[tuple[str, str]] = ()
) -> DeletedValues:
    ch = DeletedValues(*values, erasures=erasures)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


def _state(*facts: tuple[str, str]) -> WorkflowState:
    return WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        extracted_facts=[{"key": key, "value": value} for key, value in facts],
    )


async def test_a_fact_whose_value_its_writer_deleted_is_skipped_and_the_rest_are_written(
    monkeypatch: pytest.MonkeyPatch, write: _Write
) -> None:
    """The deleted value and a sentence that contains it are listed, ahead of the entry
    bulk_set refused. One read finds a deletion in the batch, then reads by halves find
    each deleted fact (`refusals.refused_rows`)."""
    ch = _policy(monkeypatch, DELETED)
    write.blacklisted = {"user_snack"}
    state = await pipeline._step_bulk_write(
        _state(
            ("phrase", DELETED),
            ("note", f"Note: {DELETED.upper()}."),
            TEA,
            ("user_snack", "User eats salted almonds."),
        ),
        {},
    )
    assert write.calls == [["user_tea", "user_snack"]]
    assert [w["memory_key"] for w in state.written] == ["user_tea"]
    assert state.refused == [
        {"memory_key": "phrase", "verdict": "forgotten"},
        {"memory_key": "note", "verdict": "forgotten"},
        {"memory_key": "user_snack", "verdict": "blacklisted"},
    ]
    # The batch, its first half, that half's two facts, and its second half.
    assert ch.reads == 1 + 1 + 2 + 1


async def test_the_batch_is_read_by_halves_not_once_per_fact(
    monkeypatch: pytest.MonkeyPatch, write: _Write
) -> None:
    """Of eight facts with one deleted, the batch is read once, then by halves down to
    that fact: 7 reads, where one read per fact would take 9."""
    ch = _policy(monkeypatch, DELETED)
    facts = [("phrase", DELETED)] + [(f"user_fact_{i}", f"User fact number {i}.") for i in range(7)]
    state = await pipeline._step_bulk_write(_state(*facts), {})
    assert write.calls == [[key for key, _ in facts[1:]]]
    assert state.refused == [{"memory_key": "phrase", "verdict": "forgotten"}]
    assert ch.reads == 7


async def test_a_capture_whose_every_fact_was_deleted_writes_nothing_and_lists_them(
    monkeypatch: pytest.MonkeyPatch, write: _Write
) -> None:
    _policy(monkeypatch, DELETED, TEA[1])
    state = await pipeline._step_bulk_write(_state(("phrase", DELETED), TEA), {})
    assert write.calls == [] and state.written == []
    assert state.refused == [
        {"memory_key": "phrase", "verdict": "forgotten"},
        {"memory_key": "user_tea", "verdict": "forgotten"},
    ]


async def test_a_capture_with_no_deleted_value_is_written_after_one_policy_read(
    monkeypatch: pytest.MonkeyPatch, write: _Write
) -> None:
    ch = _policy(monkeypatch, DELETED)
    state = await pipeline._step_bulk_write(
        _state(TEA, ("user_snack", "User eats salted almonds.")), {}
    )
    assert write.calls == [["user_tea", "user_snack"]]
    assert state.refused == [] and ch.reads == 1


@pytest.mark.parametrize(
    ("work_limit", "erasures", "error", "message"),
    [
        (3, [], ValidationError, "too large to verify"),
        (250_000, [("namespace", "n")], BackendUnavailableError, "waits for an unfinished erasure"),
    ],
)
async def test_a_value_too_large_to_verify_and_an_erasure_in_progress_still_fail_the_write(
    monkeypatch: pytest.MonkeyPatch,
    write: _Write,
    work_limit: int,
    erasures: list[tuple[str, str]],
    error: type[Exception],
    message: str,
) -> None:
    """Only a deletion is a decision about the fact; a check that could not finish
    refuses the write, as at the fence."""
    _policy(monkeypatch, DELETED, erasures=erasures)
    monkeypatch.setattr("server.memory.domain.refusals._WORK_LIMIT", work_limit)
    with pytest.raises(error, match=message):
        await pipeline._step_bulk_write(_state(TEA), {})
    assert write.calls == []


@pytest.mark.parametrize(
    ("erasures", "waits"),
    [
        ([("namespace", "other")], False),
        ([("namespace_list", '["other", "else"]')], False),
        ([("namespace", "n")], True),
        ([("namespace", "other"), ("namespace_list", '{"namespaces": [" n "]}')], True),
        ([("user_id", "someone-else")], True),
        ([("namespace_list", "not json")], True),
        ([("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS)], True),
    ],
)
async def test_an_unfinished_erasure_holds_back_only_the_intake_it_may_reach(
    monkeypatch: pytest.MonkeyPatch,
    write: _Write,
    erasures: list[tuple[str, str]],
    waits: bool,
) -> None:
    """A namespace erasure holds back writes to its own namespaces. A user erasure binds
    writers its capture finds only as it runs, so it holds back the whole organization,
    as does a scope that cannot be read or a full page of erasures."""
    ch = _policy(monkeypatch, DELETED, erasures=erasures)
    if waits:
        with pytest.raises(
            BackendUnavailableError, match="waits for an unfinished erasure that may reach it"
        ):
            await pipeline._step_bulk_write(_state(TEA), {})
        assert write.calls == []
    else:
        state = await pipeline._step_bulk_write(_state(TEA), {})
        assert write.calls == [["user_tea"]] and state.refused == []
    assert ch.reads == 1


async def test_a_typed_record_holding_a_deleted_value_is_listed_and_not_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Schema mode writes one record: refused before the write, it gets no row and no
    typed record, and the request answers with the refusal."""
    import server.memory.app.extract.handler as mx
    from server.llm.client import LLMResult
    from server.memory.app.extract import ExtractedRecord
    from server.observability import degradations
    from tests.unit.test_set_from_messages_fail_closed import _stub_projections

    degradations.begin()
    _stub_projections(monkeypatch)
    ch = DeletedValues(DELETED)
    monkeypatch.setattr(mx, "get_client", lambda: ch)

    async def _typed(*_a: Any, **_k: Any) -> tuple[ExtractedRecord, LLMResult]:
        return (
            ExtractedRecord(record={"phrase": DELETED, "amount": 4.5}),
            LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
        )

    async def _unreached(*_a: Any, **_k: Any) -> None:
        pytest.fail("a refused record reached the write")

    monkeypatch.setattr("server.memory.app.extract.extract_typed_record_iterative", _typed)
    monkeypatch.setattr(mx, "handle_memory_bulk_set", _unreached)
    monkeypatch.setattr(mx, "_write_inline_record_projection", _unreached)
    out = await mx.handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org="o",
            namespace="n",
            agent="a",
            messages=[{"role": "user", "content": "Spent 4.50 on snacks."}],
            memory_key="rec1",
            record_schema={"phrase": "string", "amount": "number"},
        )
    )
    assert out.written == []
    assert [r.model_dump() for r in out.refused] == [{"memory_key": "rec1", "verdict": "forgotten"}]
