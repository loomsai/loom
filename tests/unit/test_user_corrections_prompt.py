"""The user-corrections call's prompt (`user_corrections.PROMPT`): the definition of a
correction it asks by, the reply it asks for, the extraction prompts it leaves alone, and
the fake model's answer to it. CH-free."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.llm import customer
from server.llm.fake import FakeLLMClient
from server.memory.app import user_corrections as app
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import extraction_prompts
from server.memory.domain import user_corrections as uc
from server.memory.domain.prompt_fence import FENCE_NOTE

CODING = ["source:claude-code", "lineage:abc", "repo:r1"]


def test_prompt_states_the_definition_and_the_reply() -> None:
    words = " ".join(uc.PROMPT.split())
    # A refusal that says what is right is a correction; a bare one is not.
    assert "says, or plainly implies, what is right" in words
    assert (
        'a bare refusal of a suggestion, which states nothing to remember ("no", "skip that", "not now")'
        in words
    )
    assert "run the tests first" in words and "a correction of anyone but the assistant" in words
    # Turning the assistant's idea down with what to do instead is one, later on too; a
    # rule it could not have known, or the user's change to their own instruction, is not.
    assert "Turning down an idea the assistant suggested, in the turn shown or earlier" in words
    assert "an instruction or rule the assistant had no way to know before" in words
    assert "the user changing or widening an instruction of their own" in words
    for field in (
        '"turn"',
        '"subject"',
        '"claim"',
        '"instruction"',
        '"contradicts"',
        '"stated_by"',
    ):
        assert field in uc.PROMPT
    assert '{"user_corrections": []} when no turn corrects the assistant' in words
    # The example item is the JSON shape `validate` reads.
    start = uc.PROMPT.index('{"turn": 3')
    example = json.loads(uc.PROMPT[start : uc.PROMPT.index("}", start) + 1])
    assert example["subject"] == "package_manager" and example["contradicts"] is None
    # The memories it is shown are fenced data.
    assert uc.PROMPT.rstrip().endswith(FENCE_NOTE)


def test_extraction_prompts_carry_no_corrections_text() -> None:
    """The fact call is asked as before: no extraction prompt names user corrections."""
    for name in dir(extraction_prompts):
        text = getattr(extraction_prompts, name)
        if isinstance(text, str):
            assert "user_corrections" not in text and "USER CORRECTIONS" not in text, name


def test_prompt_size_budget() -> None:
    # A declared capture's extra call: this system prompt plus the memories and the turns.
    assert len(uc.PROMPT) < 2_600


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> None:
    """The corrections call answered by the fake model, with no customer to name."""

    async def _named() -> None:
        return None

    monkeypatch.setattr(customer, "require", _named)
    monkeypatch.setattr(app, "_extractor_client", lambda **_: FakeLLMClient())


def _state(messages: list[dict[str, Any]], **over: Any) -> WorkflowState:
    return WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        messages=messages,
        extra_tags=list(CODING),
        ask_user_corrections=True,
        **over,
    )


async def test_fake_llm_reports_correction(fake: None) -> None:
    turns = [
        {"role": "assistant", "content": "I'll install it with npm."},
        {"role": "user", "content": "no, use pnpm not npm"},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "run the tests first"},
        {"role": "assistant", "content": "We could also pin every dependency."},
        {"role": "user", "content": "no, not now"},
    ]
    found = await app.find_corrections(_state(turns))
    # A bare refusal says nothing about what is right: no correction.
    assert found.items is not None and found.usage is not None
    (item,) = found.items
    assert item["turn"] == 1 and item["subject"] == "use_pnpm_not"
    assert item["instruction"] == "use pnpm not npm"


async def test_fake_llm_names_contradicted_memory(fake: None) -> None:
    # The fake names the first shown memory that shares a long word with the correction,
    # reading past the fence markers and the scope mark.
    turns = [
        {"role": "assistant", "content": "Deploying with the fabric script."},
        {"role": "user", "content": "no, the fabric script is gone; deploy with make release"},
    ]
    nearest = {"memory_key": "log_rotation", "value": "Logs rotate daily"}
    head = {
        "memory_key": "deploy_command",
        "value": "Deploy with the fabric script",
        "scope": "s|x",
    }
    found = await app.find_corrections(
        _state(turns, existing_memories=[nearest], served_heads=[head])
    )
    assert found.items is not None
    assert [i["contradicts"] for i in found.items] == [1]
    found = await app.find_corrections(_state(turns, existing_memories=[nearest]))
    assert found.items is not None
    assert [i["contradicts"] for i in found.items] == [None]


async def test_fake_llm_names_stating_memory(fake: None) -> None:
    # A shown memory that holds the instruction whole states it, and is never the one the
    # correction contradicts.
    turns = [
        {"role": "assistant", "content": "Deploying with the fabric script."},
        {"role": "user", "content": "no, deploy with make release"},
    ]
    stating = {"memory_key": "release_steps", "value": "Deploy with make release, then tag."}
    head = {"memory_key": "deploy_command", "value": "Deploy with the fabric script"}
    found = await app.find_corrections(
        _state(turns, existing_memories=[stating], served_heads=[head])
    )
    assert found.items is not None
    assert [(i["stated_by"], i["contradicts"]) for i in found.items] == [(0, 1)]
    found = await app.find_corrections(_state(turns, existing_memories=[stating]))
    assert found.items is not None
    assert [(i["stated_by"], i["contradicts"]) for i in found.items] == [(0, None)]
