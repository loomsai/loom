"""memory.bulk_set leaves out, before it builds anything, each entry whose text a
required regression suite holds, writes the rest and lists every entry it left out with
the hash to record results under; memory.append_batch is refused whole."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.errors import ChecksRequiredError
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import MemoryBulkSetInput, MemoryBulkSetOutput, _BulkSetEntry
from server.memory.app import bulk_set, suite_holds
from server.memory.domain.suite_gate import Check, SuiteAnswer
from server.memory.store import pg_publish, suite_gate
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs

pytestmark = pytest.mark.suite_gate

_SUITE, _REVISION = "deploys", 3
_PREFIX = "deploy_"
_OLD = "Tue and Thu only; never Friday."


class _Suites:
    """The required suite `deploys` covers every key under `deploy_`; a text passes
    once its hash is in `satisfied`. Counts the reads the write path makes."""

    def __init__(self) -> None:
        self.satisfied: set[str] = set()
        self.reads: list[list[tuple[str, str]]] = []

    async def read(self, org: str, namespace: str, pairs: Any, _ch: Any) -> SuiteAnswer:
        self.reads.append(list(pairs))
        return SuiteAnswer(
            answered=frozenset((org, namespace, key, sha) for key, sha in pairs),
            checks={
                (org, namespace, key, sha): Check(
                    _SUITE,
                    _REVISION,
                    "satisfied" if sha in self.satisfied else "failed",
                    passed=1,
                    failed=0 if sha in self.satisfied else 2,
                )
                for key, sha in pairs
                if key.startswith(_PREFIX)
            },
        )


@pytest.fixture
def suites() -> Iterator[_Suites]:
    fake, before = _Suites(), suite_gate._reader
    suite_gate.use_reader(fake.read)
    yield fake
    suite_gate.use_reader(before)


def _live(memory_key: str, value: str = _OLD, **cols: Any) -> dict[str, Any]:
    return {
        "memory_key": memory_key,
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "value": json.dumps(value),
        "content_sha256": sha256_value(value),
        "version": 5,
        **cols,
    }


async def _bulk(
    monkeypatch: pytest.MonkeyPatch,
    entries: list[_BulkSetEntry],
    live: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> tuple[MemoryBulkSetOutput, StubCH, BatchEmbedder]:
    ch, embedder = StubCH(live), BatchEmbedder()
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, embedder, [])
    out = await bulk_set.handle_memory_bulk_set(
        MemoryBulkSetInput(
            org="test",
            namespace="personal",
            agent="cursor",
            user_id="u",
            session_id="s",
            entries=entries,
        ),
        **kwargs,
    )
    return out, ch, embedder


def _entry(memory_key: str, value: Any, **fields: Any) -> _BulkSetEntry:
    return _BulkSetEntry(memory_key=memory_key, value=value, memory_type="semantic", **fields)


async def test_a_held_entry_is_left_out_before_rows_are_built(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when a held entry still costs an embedding or reaches the insert, or when
    the entry beside it is not written."""
    held_text = "Any weekday before noon."
    out, ch, embedder = await _bulk(
        monkeypatch, [_entry("deploy_window", held_text), _entry("coffee", "Black, no sugar.")]
    )

    held, written = out.written
    assert (held.memory_key, held.version, held.conflict_verdict) == (
        "deploy_window",
        0,
        "checks_required",
    )
    assert written.memory_key == "coffee" and written.version > 0
    (listed,) = out.skipped_checks_required
    assert listed.model_dump() == {
        "memory_key": "deploy_window",
        "suite": _SUITE,
        "revision": _REVISION,
        "state": "failed",
        "passed": 1,
        "failed": 2,
        "unavailable": 0,
        "drifted": 0,
        "content_sha256": sha256_value(held_text),
    }
    assert [r["memory_key"] for r in ch.rows_for("loom.memory")] == ["coffee"]
    assert not any(held_text in text for batch in embedder.batches for text in batch)


async def test_a_dry_run_lists_the_same_held_entry(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when a dry run reports a held entry as one the write would store."""
    out, ch, _ = await _bulk(
        monkeypatch, [_entry("deploy_window", "Any weekday before noon.")], dry_run=True
    )
    assert [h.memory_key for h in out.skipped_checks_required] == ["deploy_window"]
    assert out.written[0].conflict_verdict == "checks_required"
    assert ch.rows_for("loom.memory") == []


async def test_a_batch_with_51_held_entries_writes_the_rest_and_lists_all_51(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when the list is cut at the 50 entries a 409 serves, or when the batch is
    refused whole."""
    entries = [_entry(f"deploy_{i}", f"window {i}") for i in range(51)]
    entries += [_entry(f"note_{i}", f"note {i}") for i in range(3)]
    out, ch, _ = await _bulk(monkeypatch, entries)

    assert [h.memory_key for h in out.skipped_checks_required] == [f"deploy_{i}" for i in range(51)]
    assert [h.content_sha256 for h in out.skipped_checks_required] == [
        sha256_value(f"window {i}") for i in range(51)
    ]
    assert sorted(r["memory_key"] for r in ch.rows_for("loom.memory")) == [
        "note_0",
        "note_1",
        "note_2",
    ]
    # One read for the whole batch before the entry loop, then the commit's own.
    assert len(suites.reads[0]) == 54


async def test_a_restatement_of_the_served_text_is_not_held(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when an entry that repeats what its key serves, here to pin it, is held:
    it serves no new text, whatever the suite holds for it."""
    out, ch, _ = await _bulk(
        monkeypatch, [_entry("deploy_window", _OLD, pinned=True)], [_live("deploy_window")]
    )
    assert out.skipped_checks_required == []
    assert out.written[0].version > 0
    (row,) = ch.rows_for("loom.memory")
    assert row["pinned"] == 1 and json.loads(row["value"]) == _OLD


async def test_an_entry_with_passing_results_for_its_text_is_written(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when a covered key stays held after its exact text has satisfied checks."""
    new = "Any weekday before noon."
    suites.satisfied.add(sha256_value(new))
    out, ch, _ = await _bulk(monkeypatch, [_entry("deploy_window", new)], [_live("deploy_window")])
    assert out.skipped_checks_required == [] and out.written[0].version > 0
    assert [json.loads(r["value"]) for r in ch.rows_for("loom.memory")] == [new]


@pytest.mark.parametrize(
    ("cols", "verdict", "listed"),
    [
        ({"pinned": 1}, "pinned", "skipped_pinned"),
        ({"lock_mode": "read_only"}, "locked", "skipped_locked"),
    ],
)
async def test_a_locked_or_pinned_key_is_reported_before_the_suite(
    monkeypatch: pytest.MonkeyPatch,
    suites: _Suites,
    cols: dict[str, Any],
    verdict: str,
    listed: str,
) -> None:
    """Fails when the suite's refusal hides the one a point write would give first: the
    owner would record results for a text the pin or lock still refuses."""
    out, ch, _ = await _bulk(
        monkeypatch,
        [_entry("deploy_window", "Any weekday before noon.")],
        [_live("deploy_window", **cols)],
    )
    assert out.written[0].conflict_verdict == verdict
    assert getattr(out, listed) == ["deploy_window"]
    assert out.skipped_checks_required == []
    assert ch.rows_for("loom.memory") == []


async def test_every_entry_of_a_key_is_judged_not_only_its_last(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when only the last entry of a key is judged: with the last one left out the
    earlier one is the key's newest row and the commit refuses the whole batch for it, or
    the earlier text goes unreported."""
    first, last = "Mornings only.", "Any weekday before noon."
    out, ch, _ = await _bulk(
        monkeypatch,
        [_entry("deploy_window", first), _entry("coffee", "Black."), _entry("deploy_window", last)],
    )
    assert [(h.memory_key, h.content_sha256) for h in out.skipped_checks_required] == [
        ("deploy_window", sha256_value(first)),
        ("deploy_window", sha256_value(last)),
    ]
    assert [w.conflict_verdict for w in out.written] == ["checks_required", "", "checks_required"]
    assert [r["memory_key"] for r in ch.rows_for("loom.memory")] == ["coffee"]


async def test_an_append_batch_with_a_held_key_is_refused_whole(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when memory.append_batch leaves an entry out instead of refusing the call
    (it is all or nothing), or when it pays the skip read it has no use for."""
    from tests.unit.test_memory_append_batch import _Authority, _input
    from tests.unit.test_suite_write_gate import _held

    authority = _Authority(monkeypatch)

    async def _refused(*_a: Any, **_k: Any) -> Any:
        raise ChecksRequiredError([_held("deploy_window")])

    monkeypatch.setattr(pg_publish, "commit", _refused)
    with pytest.raises(ChecksRequiredError) as refused:
        await bulk_set.handle_memory_append_batch(
            _input(("deploy_window", "Any weekday before noon."), ("note", "kept together"))
        )
    assert refused.value.to_detail()["held"][0]["memory_key"] == "deploy_window"
    assert authority.rows == {} and authority.commits == []
    assert suites.reads == []


async def test_a_narrowed_token_lists_the_entry_with_no_state_and_no_counts(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when a token narrowed below the namespace reads what the suite's checks
    say: the state and the counts are the namespace administrators' to read."""
    monkeypatch.setattr(suite_holds, "request_narrowed", lambda: True)
    held_text = "Any weekday before noon."
    out, _, _ = await _bulk(monkeypatch, [_entry("deploy_window", held_text)])
    (listed,) = out.skipped_checks_required
    assert listed.model_dump() == {
        "memory_key": "deploy_window",
        "suite": _SUITE,
        "revision": _REVISION,
        "state": "",
        "passed": None,
        "failed": None,
        "unavailable": None,
        "drifted": None,
        "content_sha256": sha256_value(held_text),
    }


async def test_a_skip_read_that_fails_ends_the_call_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch is written past a suite read that failed: the entries would
    reach the commit unchecked, or be embedded for a write that is then refused."""
    from server.core.errors import BackendUnavailableError

    async def _down(*_a: Any, **_k: Any) -> SuiteAnswer:
        raise RuntimeError("replica away")

    before = suite_gate._reader
    suite_gate.use_reader(_down)
    try:
        ch, embedder = StubCH(), BatchEmbedder()
        no_delete_in_flight(monkeypatch)
        wire_stubs(monkeypatch, ch, embedder, [])
        with pytest.raises(BackendUnavailableError):
            await bulk_set.handle_memory_bulk_set(
                MemoryBulkSetInput(
                    org="test",
                    namespace="personal",
                    agent="cursor",
                    entries=[_entry("coffee", "Black.")],
                )
            )
    finally:
        suite_gate.use_reader(before)
    assert ch.insert_calls == [] and embedder.batches == []


async def test_held_now_reads_only_the_heads_of_the_rows_it_would_hold(
    monkeypatch: pytest.MonkeyPatch, suites: _Suites
) -> None:
    """Fails when a caller that holds no heads has every key's head read, or when a row
    that restates what its key serves is held because its head was never read."""
    import server.memory.store as memory_repo
    from tests.unit.memory_rows import memory_head

    scope = {"org": "test", "namespace": "personal", "agent": "cursor"}
    stored = memory_head(**scope, **_live("deploy_window"))
    asked: list[list[Any]] = []

    async def _heads(keys: Any, **kwargs: Any) -> dict[Any, Any]:
        assert kwargs["sequential"] and kwargs["include_tombstoned"]
        asked.append(list(keys))
        return {memory_repo.identity_key(stored): stored}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", _heads)

    def _row(key: str, value: str) -> dict[str, Any]:
        text = json.dumps(value)
        return {**scope, "memory_key": key, "status": "active", "value": text, "value_json": "{}"}

    held = await suite_holds.held_now(
        [_row("deploy_window", _OLD), _row("deploy_freeze", "December."), _row("coffee", "Black.")],
        ch=None,
    )
    assert [h.memory_key for h in held] == ["deploy_freeze"]
    assert asked == [
        [("test", "personal", "cursor", "-", "-", "deploy_freeze")]
        + [("test", "personal", "cursor", "-", "-", "deploy_window")]
    ]
