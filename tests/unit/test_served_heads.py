"""The served memories a session capture asked for user corrections shows its corrections
call beside the nearest rows (`user_corrections.served_context`): read from the plugin's
stash and the run's read receipts, whatever the window's length, and kept out of
`existing_memories`, which the fact call reads. CH-free."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core.hashing import sha256_value
from server.memory.app import pipeline
from server.memory.app import user_corrections as app
from server.memory.app.extract.prompts import existing_memory_lines
from server.memory.app.pipeline_state import WorkflowState
from server.memory.store import read_receipts
from server.settings import settings
from tests.unit._fake_credentials import AWS_KEY_ID
from tests.unit.ch_fake import RecordingCH

CODING = ["source:claude-code", "lineage:abc", "repo:r1"]
LONG = "No, use pnpm for the package installs, not npm. " + "The build log says more. " * 80
SHA = "c" * 64


def _row(
    key: str, value: str, tags: list[str] | None = None, session: str = "S-0", sha: str = SHA
) -> Any:
    return memory_repo.MemoryRow(
        memory_id=f"id-{key}",
        org="o",
        namespace="n",
        agent="other-agent",
        user_id="-",
        session_id=session,
        memory_key=key,
        memory_type="semantic",
        value=value,
        confidence=1.0,
        version=3,
        pinned=False,
        created_at=datetime(2026, 11, 1),
        expires_at=None,
        tags=tags or [],
        content_sha256=sha,
    )


def _state(**over: Any) -> WorkflowState:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="a",
        session_id="S-1",
        run_id="run-1",
        messages=[
            {"role": "assistant", "content": "I'll run npm install."},
            {"role": "user", "content": LONG},
        ],
        extra_tags=list(CODING),
        count_user_corrections=True,
        served_keys=["package_manager"],
    )
    return WorkflowState(**{**base, **over})


class _Served:
    """The reads `served_context` makes, answered and recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows = [_row("package_manager", "Install packages with npm. " + "x" * 300)]
        self.receipts: list[str] = []
        self.receipt_calls: list[tuple[Any, ...]] = []
        self.key_calls: list[tuple[list[str], dict[str, Any]]] = []
        self.partials: list[tuple[str, str]] = []
        self.fail: Exception | None = None

        async def counting(org: str, namespace: str) -> bool:
            return True

        async def by_keys(identity: Any, keys: list[str], **kw: Any) -> list[Any]:
            self.key_calls.append((list(keys), {"identity": identity, **kw}))
            if self.fail:
                raise self.fail
            return [r for r in self.rows if r.memory_key in keys]

        async def receipts(*args: Any, **kw: Any) -> list[str]:
            self.receipt_calls.append(args)
            return list(self.receipts)

        monkeypatch.setattr(app, "counting", counting)
        monkeypatch.setattr(app, "every_live_replica_at", lambda migration: True)
        monkeypatch.setattr(memory_repo, "get_many_by_keys", by_keys)
        monkeypatch.setattr(read_receipts, "keys_served_to_run", receipts)
        monkeypatch.setattr(
            app.degradations, "partial", lambda op, kind, e=None: self.partials.append((op, kind))
        )


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> _Served:
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    return _Served(monkeypatch)


@pytest.fixture
def no_ann(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import handlers

    async def nearest(*a: Any, **kw: Any) -> list[Any]:
        raise AssertionError("a long window reads no nearest rows")

    monkeypatch.setattr(handlers, "nearest_existing_rows", nearest)


async def test_long_window_sees_served_heads(served: _Served, no_ann: None) -> None:
    state = _state()
    assert sum(len(m["content"]) for m in state.messages) > 2000
    await pipeline._step_fetch_existing_memories(state, {})
    assert state.existing_memories == []
    (head,) = state.served_heads
    assert head == {
        "memory_key": "package_manager",
        "value": served.rows[0].value[:200],
        "content_sha256": SHA,
        "scope": "everywhere",
    }
    assert state.prompt_memories() == [head]
    # Every agent's row, under the request's scope, never a 'high' one.
    ((keys, kw),) = served.key_calls
    assert keys == ["package_manager"] and kw["identity"].agent == "*"
    assert kw["identity"].session_id == "*" and kw["exclude_high_sensitivity"] is True


async def test_served_heads_include_prompt_recall_receipts(
    served: _Served, no_ann: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    served.receipts = ["package_manager"]
    state = _state(served_keys=[])
    await pipeline._step_fetch_existing_memories(state, {})
    assert [h["memory_key"] for h in state.served_heads] == ["package_manager"]
    assert state.served_keys == ["package_manager"]
    (args,) = served.receipt_calls
    assert args[:3] == ("o", "n", "run-1")
    # The recorder keys the event to the head and marks it served without a second read.
    state.user_corrections = [
        {"turn": 1, "subject": "package_manager", "instruction": "Use pnpm.", "contradicts": 0}
    ]
    rows = await _record(monkeypatch, state)
    (event,) = [r for r in rows if r["kind"] == "correction"]
    assert event["memory_key"] == "package_manager" and event["served"] == 1
    assert event["memory_sha256"] == SHA


async def test_every_served_key_marks_served(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads come from the newest served keys only, but an event is served when any key
    of the stash names its memory: here the oldest of 40, shown as a nearest row."""
    from server.memory.app import handlers

    async def nearest(*a: Any, **kw: Any) -> list[Any]:
        return [_row("key_00", "Install packages with npm.")]

    monkeypatch.setattr(handlers, "nearest_existing_rows", nearest)
    stash = [f"key_{i:02d}" for i in range(40)]
    state = _state(served_keys=stash, messages=[{"role": "user", "content": "no, use pnpm"}])
    await pipeline._step_fetch_existing_memories(state, {})
    assert state.served_keys == stash
    ((keys, _),) = served.key_calls
    assert keys == stash[-32:]  # the head candidates: the newest of the stash
    state.user_corrections = [
        {"turn": 0, "subject": "package_manager", "instruction": "Use pnpm.", "contradicts": 0}
    ]
    state.last_messages = [{"role": "assistant", "content": "I'll run npm install."}]
    rows = await _record(monkeypatch, state)
    (event,) = [r for r in rows if r["kind"] == "correction"]
    assert event["memory_key"] == "key_00" and event["served"] == 1


async def _record(monkeypatch: pytest.MonkeyPatch, state: WorkflowState) -> list[dict[str, Any]]:
    from server.memory.store import refusals
    from server.memory.store import user_corrections as store

    inserted: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], **kw: Any) -> None:
        inserted.extend(rows)

    async def no_q2(*a: Any, **kw: Any) -> set[str]:
        raise AssertionError("a served key needs no receipt read")

    async def kept(ch: Any, items: list[Any], rows: Any) -> tuple[list[Any], list[Any]]:
        return list(items), []

    async def no_match(**kw: Any) -> None:
        return None

    async def not_recording(org: str, namespace: str) -> bool:
        return False

    from server.knowledge.app import conversations

    monkeypatch.setattr(read_receipts, "keys_read_in_session", no_q2)
    monkeypatch.setattr(refusals, "without_forgotten", kept)
    monkeypatch.setattr(app, "find_match", no_match)
    monkeypatch.setattr(conversations, "namespace_recording_enabled", not_recording)
    monkeypatch.setattr(store, "insert", insert)
    await app.record(state, state.messages, [])
    return inserted


async def test_receipts_query_filters_run_id_only() -> None:
    ch = RecordingCH().on("FROM loom.read_receipts", [{"item_key": "k", "last_ts": 1}])
    keys = await read_receipts.keys_served_to_run(
        "o", "n", "run-1", datetime(2026, 11, 1), 32, ch=ch
    )
    assert keys == ["k"]
    (stmt,) = ch.statements("FROM loom.read_receipts")
    assert "run_id = {run:String}" in stmt.sql and "session_id" not in stmt.sql
    assert stmt.params["run"] == "run-1" and stmt.params["n"] == 32


@pytest.mark.parametrize("why", ["no_run", "receipts_off"])
async def test_served_heads_without_run_read_stash_only(
    served: _Served, no_ann: None, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    served.receipts = ["other_key"]
    if why == "receipts_off":
        monkeypatch.setattr(settings, "read_receipts_enabled", False)
    state = _state(run_id="-" if why == "no_run" else "run-1")
    await pipeline._step_fetch_existing_memories(state, {})
    assert served.receipt_calls == []
    assert [h["memory_key"] for h in state.served_heads] == ["package_manager"]


@pytest.mark.parametrize("why", ["undeclared", "conversation", "switch_off", "fleet_behind"])
async def test_served_heads_only_when_declared(
    served: _Served, no_ann: None, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    async def off(org: str, namespace: str) -> bool:
        return False

    over: dict[str, Any] = {}
    if why == "undeclared":
        over["count_user_corrections"] = False
    elif why == "conversation":
        over["extra_tags"] = ["repo:r1"]
    elif why == "switch_off":
        monkeypatch.setattr(app, "counting", off)
    else:
        monkeypatch.setattr(app, "every_live_replica_at", lambda migration: False)
    state = _state(**over)
    await pipeline._step_fetch_existing_memories(state, {})
    assert state.ask_user_corrections is False
    assert state.served_keys == ["package_manager"] and state.served_heads == []
    assert served.key_calls == [] and served.receipt_calls == []


async def test_served_heads_failure_keeps_ann_rows(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import handlers

    async def nearest(*a: Any, **kw: Any) -> list[Any]:
        return [_row("test_command", "Run make test.")]

    monkeypatch.setattr(handlers, "nearest_existing_rows", nearest)
    served.fail = TimeoutError("slow")
    state = _state(messages=[{"role": "user", "content": "no, use pnpm with npm aside"}])
    await pipeline._step_fetch_existing_memories(state, {})
    assert [m["memory_key"] for m in state.existing_memories] == ["test_command"]
    assert state.served_heads == [] and state.served_keys == ["package_manager"]
    assert served.partials == [("memory.set_from_messages", "served_heads_unread")]
    assert state.errors == []


async def test_served_heads_skip_high_and_out_of_line(served: _Served, no_ann: None) -> None:
    served.rows = [
        _row("package_manager", f"The npm token is {AWS_KEY_ID}."),
        _row("npm_registry", "Use the npm mirror.", ["scope:session", "lineage:other"]),
        _row("npm_cache", "The npm cache is warm.", ["scope:session", "lineage:abc"]),
    ]
    state = _state(served_keys=["package_manager", "npm_registry", "npm_cache"])
    await pipeline._step_fetch_existing_memories(state, {})
    assert [h["memory_key"] for h in state.served_heads] == ["npm_cache"]


async def test_served_session_head_is_marked(served: _Served, no_ann: None) -> None:
    served.rows = [
        _row("staging_url", "Use the staging URL for now.", ["scope:session", "lineage:abc"]),
        _row("package_manager", "Install packages with npm."),
    ]
    state = _state(
        served_keys=["package_manager", "staging_url"],
        messages=[
            {"role": "assistant", "content": "I'll use the staging URL."},
            {"role": "user", "content": "Always use the staging URL; npm packages too. " * 50},
        ],
    )
    await pipeline._step_fetch_existing_memories(state, {})
    by_key = {h["memory_key"]: h for h in state.served_heads}
    assert by_key["staging_url"]["scope"].startswith("session|")
    assert by_key["package_manager"]["scope"] == "everywhere"
    prompt = "\n".join(existing_memory_lines(state.prompt_memories()))
    at = {h["memory_key"]: i for i, h in enumerate(state.prompt_memories())}
    assert f"  [{at['staging_url']}] [this session only] <<memory {at['staging_url']} " in prompt
    assert f"  [{at['package_manager']}] <<memory {at['package_manager']} " in prompt


async def test_served_heads_skip_known_keys(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import handlers

    async def nearest(*a: Any, **kw: Any) -> list[Any]:
        return [_row("package_manager", "Install packages with npm.")]

    monkeypatch.setattr(handlers, "nearest_existing_rows", nearest)
    state = _state(messages=[{"role": "user", "content": "no, pnpm not npm"}])
    await pipeline._step_fetch_existing_memories(state, {})
    assert [m["memory_key"] for m in state.existing_memories] == ["package_manager"]
    assert state.served_heads == [] and served.key_calls == []


async def test_served_heads_stay_out_of_existing_memories(served: _Served, no_ann: None) -> None:
    value = "Install packages with npm."
    served.rows = [_row("package_manager", value, sha=sha256_value(value))]
    state = _state()
    await pipeline._step_fetch_existing_memories(state, {})
    assert state.existing_memories == [] and len(state.served_heads) == 1
    # A fact equal to a head is no repeat for the hash dedup: the write path's checks judge it.
    state.extracted_facts = [{"key": "package_manager", "value": value}]
    await pipeline._step_hash_dedup(state, {})
    assert [f["key"] for f in state.extracted_facts] == ["package_manager"]
    assert state.skipped_dedup == 0
