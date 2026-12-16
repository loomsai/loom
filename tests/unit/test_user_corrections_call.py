"""The user-corrections call (`user_corrections.find_corrections`): a model call of its own
beside the fact call, for a capture asked for user corrections only. The fact call's prompt
and input are the same whether or not the capture declared it, pinned byte for byte against
a golden file whose bytes a build without user corrections sends. Regenerate the golden
with `python -m tests.unit.test_user_corrections_call --capture` ONLY when the extraction
prompt changes on purpose. CH-free."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from server.llm import customer
from server.llm.client import LLMResult
from server.memory.app import pipeline
from server.memory.app import user_corrections as app
from server.memory.app.extract.models import ExtractionError
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import user_corrections as uc
from server.memory.domain.extraction_policy import policy_block
from server.observability.genai import current_stage
from server.settings import settings

GOLDEN = Path(__file__).parent / "fixtures" / "user_corrections_fact_call_golden.json"
CODING = ["source:claude-code", "lineage:abc", "repo:r1"]
NEAREST = {"memory_key": "test_command", "value": "Run make test before a push.", "scope": ""}
HEAD = {
    "memory_key": "package_manager",
    "value": "Install packages with npm.",
    "content_sha256": "c" * 64,
    "scope": "session|abc",
}
# Two windows: a short one the nearest-rows read answered, and one over 1,200 characters
# that read none (`existing_context_limit`), where a head would be the only stored row.
SCENARIOS: dict[str, dict[str, Any]] = {
    "short_window": {
        "messages": [
            {"role": "assistant", "content": "I'll install it with npm."},
            {"role": "user", "content": "no, use pnpm, not npm"},
        ],
        "existing_memories": [NEAREST],
    },
    "long_window": {
        "messages": [
            {"role": "assistant", "content": "I'll install it with npm. " * 30},
            {"role": "user", "content": "No, use pnpm for the installs. " * 30},
        ],
        "existing_memories": [],
    },
}


class _Routed:
    """A model client that answers the corrections call and the fact call apart, and keeps
    each call with the stage it ran under and how many calls were in flight at its start."""

    provider = "fake"
    model = "fake-routed"

    def __init__(self, corrections: str | BaseException = '{"user_corrections": []}') -> None:
        self.corrections = corrections
        self.calls: list[dict[str, Any]] = []
        self.in_flight = 0

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        asked = _is_corrections(system)
        self.calls.append(
            {"system": system, "user": user, "stage": current_stage(), "busy": self.in_flight}
        )
        self.in_flight += 1
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        reply = self.corrections if asked else '{"facts": []}'
        if isinstance(reply, BaseException):
            raise reply
        return LLMResult(
            text=reply,
            tokens_in=100 if asked else 1000,
            tokens_out=10 if asked else 50,
            provider=self.provider,
            model=self.model,
        )

    def fact_calls(self) -> list[dict[str, str]]:
        return [
            {"system": c["system"], "user": c["user"]}
            for c in self.calls
            if not _is_corrections(c["system"])
        ]

    def corrections_calls(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if _is_corrections(c["system"])]


def _is_corrections(system: str) -> bool:
    """The corrections call's system prompt, the operator's policy block after it or not."""
    return system.startswith(uc.PROMPT)


def _install(monkeypatch: pytest.MonkeyPatch, llm: _Routed) -> None:
    """The client both calls take, no namespace read for the coverage sweep, and a fence
    secret of the test's own, so a memory's markers carry the same nonce everywhere."""

    async def no_sweep(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(settings, "prompt_fence_secret", "user-corrections-golden")
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    monkeypatch.setattr(app, "_extractor_client", lambda **_: llm)
    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", no_sweep)


def _state(name: str, **over: Any) -> WorkflowState:
    """A coding capture of the scenario's window, as the fetch step leaves it; `over` adds
    the user-correction fields."""
    scenario = SCENARIOS[name]
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="a",
        messages=[dict(m) for m in scenario["messages"]],
        extra_tags=list(CODING),
        existing_memories=[dict(m) for m in scenario["existing_memories"]],
        observation_date="2026-11-18",
    )
    return WorkflowState(**{**base, **over})


def _declared(name: str) -> WorkflowState:
    return _state(
        name,
        count_user_corrections=True,
        ask_user_corrections=True,
        served_keys=["package_manager"],
        served_heads=[dict(HEAD)],
    )


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_fact_call_is_the_same_whatever_the_capture_declares(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    golden = json.loads(GOLDEN.read_text())[name]
    seen: list[list[dict[str, str]]] = []
    for state in (_state(name), _declared(name)):
        llm = _Routed()
        _install(monkeypatch, llm)
        await pipeline._step_llm_extract(state, {})
        seen.append(llm.fact_calls())
    assert seen == [golden, golden]


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_corrections_call_shows_memories_and_answered_turns(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    llm = _Routed()
    _install(monkeypatch, llm)
    state = _declared(name)
    await pipeline._step_llm_extract(state, {})
    (call,) = llm.corrections_calls()
    assert call["stage"] == "extract_user_corrections"
    user = call["user"]
    shown = state.prompt_memories()
    assert user.startswith("existing_memories (name one by its integer index):\n  [0] ")
    # The head is printed after the nearest rows, with its scope mark, as the extractor would.
    assert f"  [{len(shown) - 1}] [this session only] <<memory {len(shown) - 1} " in user
    told = str(state.messages[0]["content"]).strip()
    tail = told if len(told) <= uc.CONTEXT_CHARS else "…" + told[-uc.CONTEXT_CHARS :]
    said = str(state.messages[1]["content"]).strip()
    assert user.endswith(
        "\n---\nuser_turns (each after the end of the assistant turn it answers):\n"
        f"[assistant] {tail}\n[1:user] {said}"
    )
    assert state.user_corrections == []


async def test_corrections_call_ends_with_the_operator_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The policy that bounds the fact call bounds the corrections call too: its claims and
    instructions are model text written from the same turns."""
    policy = "Never store customer names."
    llm = _Routed()
    _install(monkeypatch, llm)
    state = _declared("short_window")
    state.operator_policy = policy
    await pipeline._step_llm_extract(state, {})
    (call,) = llm.corrections_calls()
    assert call["system"] == uc.PROMPT + policy_block(policy)
    (fact,) = llm.fact_calls()
    assert fact["system"].endswith(policy_block(policy))


@pytest.mark.parametrize("why", ["undeclared", "no_answered_turn"])
async def test_no_corrections_call(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    llm = _Routed()
    _install(monkeypatch, llm)
    if why == "undeclared":
        state = _state("short_window")
    else:
        state = _declared("short_window")
        state.messages = [{"role": "user", "content": "no, use pnpm, not npm"}]
    await pipeline._step_llm_extract(state, {})
    assert llm.corrections_calls() == [] and len(llm.fact_calls()) == 1
    # Not asked: not examined. Asked, with no turn that answers the assistant: none found.
    assert state.user_corrections == (None if why == "undeclared" else [])


async def test_corrections_call_runs_beside_the_fact_call(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = _Routed()
    _install(monkeypatch, llm)
    state = _declared("short_window")
    await pipeline._step_llm_extract(state, {})
    # The second call started while the first was in flight.
    assert sorted(c["busy"] for c in llm.calls) == [0, 1]
    # Its tokens are the capture's spend too.
    assert (state.tokens_in, state.tokens_out) == (1100, 60)
    assert (state.llm_provider, state.llm_model) == ("fake", "fake-routed")


@pytest.mark.parametrize(
    ("reply", "spent"),
    [
        (TimeoutError("provider"), 0),
        ("no json here", 100),
        ('{"user_corrections": {"turn": 1}}', 100),
        ('{"facts": []}', 100),
    ],
)
async def test_unanswered_call_keeps_the_facts(
    monkeypatch: pytest.MonkeyPatch, reply: str | BaseException, spent: int
) -> None:
    partials: list[tuple[str, str]] = []
    monkeypatch.setattr(
        app.degradations, "partial", lambda op, kind, e=None: partials.append((op, kind))
    )
    llm = _Routed(corrections=reply)
    _install(monkeypatch, llm)
    state = _declared("short_window")
    await pipeline._step_llm_extract(state, {})
    assert len(llm.fact_calls()) == 1 and state.errors == []
    assert state.user_corrections is None
    assert partials == [("memory.set_from_messages", "user_corrections_unread")]
    assert state.tokens_in == 1000 + spent


async def test_held_call_holds_the_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    held = customer.HOLDS[0]("no customer named")
    llm = _Routed(corrections=held)
    _install(monkeypatch, llm)
    with pytest.raises(customer.HOLDS):
        await pipeline._step_llm_extract(_declared("short_window"), {})


class _OneFails(_Routed):
    """A client whose `failing` call raises `error` once the other call is in flight, and
    whose other call waits until it is cancelled, which it keeps."""

    def __init__(self, failing: str, error: BaseException) -> None:
        super().__init__()
        self.failing = failing
        self.error = error
        self.waiting = asyncio.Event()
        self.cancelled: list[str] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        call = "corrections" if _is_corrections(system) else "facts"
        if call == self.failing:
            await self.waiting.wait()
            raise self.error
        self.waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.append(call)
            raise
        raise AssertionError("the waiting call was never cancelled")


@pytest.mark.parametrize(
    ("failing", "error"),
    [
        ("corrections", customer.HOLDS[0]("no customer named")),
        ("facts", ExtractionError("provider failed")),
    ],
)
async def test_a_call_that_raises_stops_the_other(
    monkeypatch: pytest.MonkeyPatch, failing: str, error: BaseException
) -> None:
    """A held corrections call stops the fact call, and a failed fact call stops the
    corrections call: the capture is replayed or refused whole, so nothing spends on it
    meanwhile, and the error reaches the handler as it was raised."""
    llm = _OneFails(failing, error)
    _install(monkeypatch, llm)
    with pytest.raises(type(error)) as raised:
        await pipeline._step_llm_extract(_declared("short_window"), {})
    assert raised.value is error
    assert llm.cancelled == ["facts" if failing == "corrections" else "corrections"]


async def test_cache_counts_include_the_corrections_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The corrections call's wrapper counts its cache hits and misses apart from the fact
    call's; the capture answers both, as it does their tokens."""

    class _Cached(_Routed):
        hits, misses = 1, 2  # as `CachedLLMClient` counts them

    _install(monkeypatch, _Routed())
    monkeypatch.setattr(app, "_extractor_client", lambda **_: _Cached())
    state = _declared("short_window")
    await pipeline._step_llm_extract(state, {})
    assert (state.llm_cache_hits, state.llm_cache_misses) == (1, 2)
    assert state.tokens_in == 1100


async def test_items_are_kept_whole_and_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every listed object is kept, past `MAX_ITEMS` too: the recorder reads the first ones
    and counts the turn of each as reported."""
    item = {"turn": 1, "subject": "package_manager", "instruction": "use pnpm"}
    reply = json.dumps({"user_corrections": ["x", 3, *[item] * (uc.MAX_ITEMS + 2)]})
    llm = _Routed(corrections="```json\n" + reply + "\n```")
    _install(monkeypatch, llm)
    found = await app.find_corrections(_declared("short_window"))
    assert found.items == [item] * (uc.MAX_ITEMS + 2)
    assert found.usage is not None and found.usage.tokens_in == 100


async def _capture() -> dict[str, list[dict[str, str]]]:
    """Each scenario's fact calls for an undeclared capture, which a build without user
    corrections runs alike."""
    out: dict[str, list[dict[str, str]]] = {}
    for name in sorted(SCENARIOS):
        mp = pytest.MonkeyPatch()
        llm = _Routed()
        try:
            _install(mp, llm)
            await pipeline._step_llm_extract(_state(name), {})
        finally:
            mp.undo()
        out[name] = llm.fact_calls()
    return out


if __name__ == "__main__" and "--capture" in sys.argv:
    GOLDEN.write_text(json.dumps(asyncio.run(_capture()), indent=2, ensure_ascii=False) + "\n")
