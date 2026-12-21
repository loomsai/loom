"""The suggestion pass leaves extraction as it is: a coding capture makes the same fact and
verifier calls, byte for byte, and writes, refuses and holds the same rows with the pass on
or off. With it on, the capture writes one job after its write, one that only adopted
stored rows included; with it off, none.

`fixtures/link_suggestions/capture_golden.json` holds the hash of each call. Regenerate it
only when the extraction or verifier prompt changes on purpose:

    python -m tests.unit.test_link_suggestions_capture --capture
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetResult
from server.memory.app import bulk_set, fix_records, link_suggestions, pipeline, pipeline_state
from server.memory.store import link_suggestions as store
from server.settings import settings
from tests.unit.llm_fake import ScriptedLLM

GOLDEN = Path(__file__).parent / "fixtures" / "link_suggestions" / "capture_golden.json"
MESSAGES = [
    {"role": "user", "content": "The export must read row ids from the ledger, never the cache."},
    {"role": "assistant", "content": "Changed `export_rows` in src/export.py to read the ledger."},
    {"role": "user", "content": "Keep the nightly export under one hour; it blocks the close."},
]
FACTS = {
    "facts": [
        {
            "key": "export_reads_ledger",
            "value": "The export reads row ids from the ledger, never from the cache.",
            "tags": ["code"],
            "source_message_indices": [0],
        },
        {
            "key": "nightly_export_deadline",
            "value": "The nightly export must finish within one hour because it blocks the close.",
            "tags": ["code"],
            "source_message_indices": [2],
        },
        {
            "key": "pinned_key",
            "value": "A fact whose key is pinned is refused by the write.",
            "tags": ["code"],
            "source_message_indices": [2],
        },
    ]
}
VERDICTS = {"verdicts": []}
STEPS = ("loom.llm_extract", "loom.verify_durable", "loom.bulk_write")


class _Switch:
    async def on(self, org: str, namespace: str) -> bool:
        return True


def _capture() -> pipeline_state.WorkflowState:
    return pipeline_state.WorkflowState(
        org="acme",
        namespace="team",
        agent="claude-code",
        session_id="sess-1",
        messages=[dict(m) for m in MESSAGES],
        extra_tags=["source:claude-code", "repo:loom", "branch:main", "work:export"],
    )


def _wire(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> dict[str, Any]:
    """Scripted models and a recorded write; the suggestion gate open but for `on`."""
    seen: dict[str, Any] = {
        "extract": ScriptedLLM([json.dumps(FACTS)], repeat_last=True),
        "verify": ScriptedLLM([json.dumps(VERDICTS)], repeat_last=True),
        "jobs": [],
        "entries": [],
    }

    async def bulk(input: MemoryBulkSetInput, **_: Any) -> Any:
        seen["entries"].extend(e.model_dump(mode="json") for e in input.entries)
        written = [
            _BulkSetResult(
                memory_key=e.memory_key,
                version=0 if e.memory_key == "pinned_key" else 1,
                memory_id="" if e.memory_key == "pinned_key" else f"id-{e.memory_key}",
                conflict_verdict="pinned" if e.memory_key == "pinned_key" else "",
            )
            for e in input.entries
        ]
        return SimpleNamespace(written=written, stage_ms={}, proposed=[])

    async def never(*_: Any, **__: Any) -> bool:
        return False

    async def no_neighbours(state: Any, facts: list[Any]) -> list[list[Any]]:
        return [[] for _ in facts]

    async def no_undecided(state: Any, near: Any) -> frozenset[str]:
        return frozenset()

    async def kept(ch: Any, scope: Any, entries: list[Any]) -> tuple[list[Any], list[Any]]:
        return entries, []

    async def put_jobs(rows: list[dict[str, Any]], **_: Any) -> None:
        seen["jobs"].extend(rows)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(settings, "memory_extract_coverage_sweep_auto_min_uncovered", 0)
    # The lookups a capture makes before its calls, which would otherwise fail open.
    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", nothing)
    monkeypatch.setattr(fix_records, "activity_of", nothing)
    monkeypatch.setattr(
        "server.memory.app.extract.extract._extractor_client", lambda **_: seen["extract"]
    )
    monkeypatch.setattr(pipeline, "_verify_clients", lambda state: [seen["verify"]])
    monkeypatch.setattr(pipeline, "_stored_neighbours", no_neighbours)
    monkeypatch.setattr(pipeline, "_undecided_ids", no_undecided)
    monkeypatch.setattr(pipeline, "_newest_wins", never)
    monkeypatch.setattr(pipeline, "drop_deleted_values", kept)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    monkeypatch.setattr(settings, "memory_link_suggestions_enabled", on)
    monkeypatch.setattr(link_suggestions, "every_live_replica_at", lambda m: True)
    monkeypatch.setattr(link_suggestions, "model_missing", lambda: None)
    monkeypatch.setattr(link_suggestions, "LINK_SUGGESTIONS", _Switch())
    monkeypatch.setattr(link_suggestions, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(store, "put_jobs", put_jobs)
    return seen


async def _run(state: pipeline_state.WorkflowState) -> pipeline_state.WorkflowState:
    for step in STEPS:
        await pipeline._REGISTRY[step](state, {})
    return state


def _digest(call: Any) -> str:
    text = json.dumps(
        [call.system, call.user, call.max_tokens, call.response_format], sort_keys=True
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _capture_run(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> dict[str, Any]:
    seen = _wire(monkeypatch, on=on)
    state = asyncio.run(_run(_capture()))
    return seen | {
        "calls": {
            "extract": [_digest(c) for c in seen["extract"].calls],
            "verify": [_digest(c) for c in seen["verify"].calls],
        },
        "outcome": {
            "written": state.written,
            "refused": state.refused,
            "proposed": state.proposed,
        },
    }


def test_fact_and_verifier_calls_are_byte_identical_on_and_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pass changes a fact or verifier call, or the calls move from the
    recorded ones (regenerate only for an intended prompt change)."""
    on = _capture_run(monkeypatch, on=True)
    off = _capture_run(monkeypatch, on=False)
    assert on["calls"] == off["calls"]
    assert on["calls"]["extract"] and on["calls"]["verify"]
    assert on["calls"] == json.loads(GOLDEN.read_text())["calls"]


def test_written_refused_proposed_equal_on_and_off(monkeypatch: pytest.MonkeyPatch) -> None:
    on = _capture_run(monkeypatch, on=True)
    off = _capture_run(monkeypatch, on=False)
    assert on["outcome"] == off["outcome"] and on["entries"] == off["entries"]
    assert [r["memory_key"] for r in on["outcome"]["refused"]] == ["pinned_key"]


def test_one_job_when_on_none_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a capture with the pass on writes other than one job naming its written
    rows, or one with it off writes any."""
    on = _capture_run(monkeypatch, on=True)
    [job] = on["jobs"]
    assert job["memory_ids"] == ["id-export_reads_ledger", "id-nightly_export_deadline"]
    assert job["line_tags"] == ["repo:loom", "branch:main", "work:export"]
    assert _capture_run(monkeypatch, on=False)["jobs"] == []


def test_adopted_only_capture_enqueues(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a capture that only adopted a stored undecided row, which the write leaves
    early, writes no job."""
    seen = _wire(monkeypatch, on=True)

    async def adopt(state: Any, pairs: list[Any]) -> list[Any]:
        for fact, memory_id in pairs:
            state.adopted_links.append(("dec:export-from-ledger", memory_id, fact))
        return []

    monkeypatch.setattr(pipeline, "_adopt", adopt)
    state = _capture()
    state.messages = [{"role": "user", "content": "Yes, go with the ledger."}]
    state.adopting = [({"key": "dec:export-from-ledger", "value": "Use the ledger."}, "m-dec")]
    asyncio.run(pipeline._REGISTRY["loom.bulk_write"](state, {}))
    assert state.written == []
    [job] = seen["jobs"]
    assert job["memory_ids"] == ["m-dec"]


def _record() -> None:
    """Write the golden calls: run under pytest's monkeypatch outside a test."""
    patch = pytest.MonkeyPatch()
    try:
        calls = _capture_run(patch, on=False)["calls"]
    finally:
        patch.undo()
    GOLDEN.write_text(json.dumps({"calls": calls}, indent=2) + "\n")
    print(f"wrote {GOLDEN}")


if __name__ == "__main__":
    if sys.argv[1:] != ["--capture"]:
        raise SystemExit("usage: python -m tests.unit.test_link_suggestions_capture --capture")
    _record()
