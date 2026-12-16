"""A coding plugin's session capture keeps reusable codebase knowledge, not the
session's own edits: the extractor's coding-session rules, the calls it makes,
the verifier's prompt and the code-location rule."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.llm.client import LLMResult
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.app import bulk_set, durability_verifier, pipeline, pipeline_state
from server.memory.app.extract import ExtractionResult, extract_from_messages
from server.memory.app.extract.extract import _extraction_system_prompt
from server.memory.app.extract.parse import _parse_fact_list
from server.memory.app.extract.prompts import _extraction_base_prompt
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.app.trajectory_notes import TRAJECTORY_EXTRACTION_INSTRUCTIONS
from server.memory.domain import durable_facts
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_RETRY_ADDENDUM,
    _CODING_SESSION_SYSTEM_PROMPT,
    CODING_SESSION_ANCHOR,
)
from server.memory.domain.prompt_fence import FENCE_NOTE
from server.settings import settings
from tests.unit.llm_fake import ScriptedLLM

_MESSAGES = [
    {"role": "user", "content": "Make the JSON provider serialize timedelta as seconds."},
    {"role": "assistant", "content": "`_default` in src/json/provider.py has a new branch."},
]


@pytest.mark.parametrize("compact", [False, True])
def test_a_coding_session_is_extracted_with_its_own_prompt_at_every_size(compact: bool) -> None:
    assert CODING_SESSION_ANCHOR not in _extraction_base_prompt(compact)

    def system_prompt(existing: list[dict[str, str]] | None, session: bool = True) -> str:
        return _extraction_system_prompt(
            compact,
            existing_memories=existing,
            namespace_categories=None,
            custom_instructions="",
            agent_learnings=session,  # not read for a coding session
            coding_session=session,
        )

    prompt = system_prompt(None)
    # No conversation rule or example, no examples preamble and no flag-gated block.
    assert prompt == _CODING_SESSION_SYSTEM_PROMPT
    assert "EXAMPLE 1" not in prompt
    # Most captures hold nothing to keep, so this prompt is what their call costs: the
    # sizes the extraction page states, against the conversation prompt's shortest form.
    assert len(prompt) < 10500
    assert 5 * len(prompt) < len(system_prompt(None, session=False))
    # Shown existing memories, which only a short capture is, it ends with the
    # fence note: the one other system text a session capture is sent.
    existing = [{"memory_key": "k0", "value": "User lives in Lyon."}]
    assert system_prompt(existing) == prompt + "\n\n" + FENCE_NOTE


def test_the_coding_session_prompt_ends_with_a_schema_the_parser_reads() -> None:
    prompt = _CODING_SESSION_SYSTEM_PROMPT
    anchor = prompt[prompt.index("The example's fact in this schema:") :]
    (fact,) = _parse_fact_list(anchor[: anchor.index("\n\n")])
    assert fact.memory_key == "request_init_parse_header_none"
    assert [(s, o) for s, _, o in fact.relations] == [("request.__init__", "parse_header")]
    assert fact.relation_phrases == ["indexes_result_of"]
    assert fact.source_message_indices == [0]
    assert len(fact.entities) == 4 and fact.tags == ["code", "pitfall"]
    # The schema is the last section, so a sweep's prompt takes it without the rules.
    slim = slim_sweep_system_prompt(prompt, "")
    assert "source_message_indices" in slim and "DO NOT EXTRACT" not in slim


def test_the_session_schema_names_every_field_the_write_step_acts_on() -> None:
    schema = _CODING_SESSION_SYSTEM_PROMPT.partition("OUTPUT SCHEMA")[2]
    # A field the schema leaves out keeps the parser's default: no link to the
    # memory a fact refines, no ownership tag, no retirement on a forget request,
    # no end to a state the user bounded.
    for name in (
        "key",
        "value",
        "tags",
        "entities",
        "topics",
        "linked_keys",
        "source_message_indices",
        "temporal_anchor",
        "valid_to",
        "foresight",
        "relations",
        "about",
        "stage",
        "forget",
        "scope",
    ):
        assert f'\n  "{name}": ' in schema, name


def test_prompt_asks_scope() -> None:
    """The user list keeps an instruction the user limits to this session or branch, with
    `scope` set, and still drops a request for one step; unsure stays everywhere."""
    rules = _CODING_SESSION_SYSTEM_PROMPT.partition("WHAT THE USER STATES")[2]
    rules = " ".join(rules.partition(CODING_SESSION_ANCHOR)[0].split())
    assert "limits to the rest of this session or to this branch" in rules
    assert '"skip the tests this time"' in rules and "is a fact with `scope` set" in rules
    assert "When unsure whether it outlives the current step, it is not a fact." in rules
    dont = _CODING_SESSION_SYSTEM_PROMPT.partition("DO NOT EXTRACT:")[2].partition("\n\n")[0]
    assert "a request for one step of the task" in " ".join(dont.split())
    assert "instructions that hold for this session only" not in " ".join(dont.split())
    schema = _CODING_SESSION_SYSTEM_PROMPT.partition("OUTPUT SCHEMA")[2]
    field = " ".join(schema.partition('\n  "scope": ')[2].partition('\n  "')[0].split())
    assert field.startswith('"session" when') and '"branch" when' in field
    assert "whenever you are unsure (it applies everywhere)" in field


def test_parse_scope_values() -> None:
    def scope_of(raw: object) -> str:
        reply = {"facts": [{"key": "k", "value": "Skip the tests.", "scope": raw}]}
        (fact,) = _parse_fact_list(json.dumps(reply))
        return fact.scope

    assert [scope_of(v) for v in ("session", " Session ", "SESSION")] == ["session"] * 3
    assert [scope_of(v) for v in ("branch", "Branch")] == ["branch"] * 2
    assert [scope_of(v) for v in ("everywhere", "person", "", None, 1, ["session"])] == [""] * 6
    (fact,) = _parse_fact_list(json.dumps({"facts": [{"key": "k", "value": "v"}]}))
    assert fact.scope == ""


def test_existing_memories_explains_scope_marks() -> None:
    def system_prompt(session: bool) -> str:
        return _extraction_system_prompt(
            False,
            existing_memories=[{"memory_key": "k0", "value": "Skip the tests.", "scope": "s|a"}],
            namespace_categories=None,
            custom_instructions="",
            agent_learnings=False,
            coding_session=session,
        )

    section = system_prompt(True).partition("\nEXISTING MEMORIES\n")[2]
    section = section.partition("\nOUTPUT SCHEMA\n")[0]
    section = " ".join(section.split())
    assert "A memory marked [this session only] or [this branch only] holds only" in section
    assert "emit that fact without `scope`" in section
    conversation = system_prompt(False)
    assert "[this session only]" not in conversation and '"scope":' not in conversation


def test_the_user_list_asks_for_a_proposed_option_and_for_a_users_decision_of_one() -> None:
    """A schema field alone extracts nothing: the list of what a user turn states asks
    for an undecided option as a proposed fact, and for a user turn that accepts or
    rejects one for the project, even phrased as "do it now", as a decision."""
    rules = _CODING_SESSION_SYSTEM_PROMPT.partition("WHAT THE USER STATES")[2]
    rules = " ".join(rules.partition(CODING_SESSION_ANCHOR)[0].split())
    assert '"stage": "proposed"' in rules
    assert "accepts or rejects an option for the project" in rules
    assert '"do it now"' in rules and "is a decision: one fact citing that turn" in rules
    # Putting an option off is no decision.
    assert '"leave it for another day") decides nothing: the option stays proposed' in rules
    # The task-only sentence still follows the list: "for this spike" is no fact.
    assert rules.index('"stage": "proposed"') < rules.index("for this task alone")


def test_the_stage_field_is_one_word_and_the_hedge_is_on_the_value() -> None:
    """The model read "Its value is the option, then ' — floated by …'" as the stage's own
    value and wrote the hedge there: the field now says it is the one word."""
    schema = _CODING_SESSION_SYSTEM_PROMPT.partition("OUTPUT SCHEMA")[2]
    field = " ".join(schema.partition('\n  "stage": ')[2].partition('\n  "')[0].split())
    assert 'the one word "proposed" and nothing after it' in field
    assert 'The fact\'s "value" is the option, then " — floated by the assistant"' in field


def test_parse_reads_stage_in_any_case_and_nothing_else() -> None:
    def stage_of(raw: object) -> str:
        reply = {"facts": [{"key": "k", "value": "Use pnpm.", "stage": raw}]}
        (fact,) = _parse_fact_list(json.dumps(reply))
        return fact.stage

    assert [stage_of(v) for v in ("proposed", " Proposed ", "PROPOSED")] == ["proposed"] * 3
    assert [stage_of(v) for v in ("decided", "", None, 1, ["proposed"])] == [""] * 5
    # The first word decides: another word that starts with "propos" is no stage.
    assert [stage_of(v) for v in ("proposal", "proposedly", "not proposed")] == [""] * 3
    (fact,) = _parse_fact_list(json.dumps({"facts": [{"key": "k", "value": "v"}]}))
    assert fact.stage == ""


_OPTION = "Move CI caching to a Redis sidecar"


@pytest.mark.parametrize(
    ("stage", "stored"),
    [
        # Stages a model wrote after the prompt said "Its value is the option, then …".
        (
            "proposed — floated by the assistant; no user reply",
            f"{_OPTION} — floated by the assistant; no user reply",
        ),
        (
            "proposed — floated by the assistant; no user reply yet",
            f"{_OPTION} — floated by the assistant; no user reply yet",
        ),
        (
            "proposed — candidate names dump, export, snapshot floated by the user; the user"
            " said to decide later with the team",
            _OPTION,
        ),
        ("proposed", _OPTION),
        ("Proposed", _OPTION),
        ("proposed (floated by the user)", f"{_OPTION} — floated by the user"),
        ("proposed: suggested by the assistant", f"{_OPTION} — floated by the assistant"),
        ("proposed, maybe later", _OPTION),
    ],
)
def test_parse_reads_a_stage_that_starts_with_proposed(stage: str, stored: str) -> None:
    """A stage whose first word is "proposed" is "proposed". A hedge written after the
    word moves onto the value in the canonical form; any other words after it are dropped."""
    reply = {"facts": [{"key": "ci_cache", "value": _OPTION, "stage": stage}]}
    (fact,) = _parse_fact_list(json.dumps(reply))
    assert (fact.stage, fact.value) == ("proposed", stored)


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        # A sentence's full stop does not stay between the option and the moved hedge.
        (f"{_OPTION}.", f"{_OPTION} — floated by the assistant"),
        # The value's own hedge wins over the stage's.
        (f"{_OPTION}, suggested by the user", f"{_OPTION} — floated by the user"),
    ],
)
def test_parse_moves_a_stage_hedge_onto_the_value(value: str, stored: str) -> None:
    proposed = {"key": "ci_cache", "value": value, "stage": "proposed — floated by the assistant"}
    (fact,) = _parse_fact_list(json.dumps({"facts": [proposed]}))
    assert (fact.stage, fact.value) == ("proposed", stored)


@pytest.mark.parametrize(
    ("written", "stored"),
    [
        (f"{_OPTION}—floated by the assistant", f"{_OPTION} — floated by the assistant"),
        (
            f"{_OPTION} (floated by the assistant; the user said maybe later)",
            f"{_OPTION} — floated by the assistant; the user said maybe later",
        ),
        (f"{_OPTION}, suggested by the assistant", f"{_OPTION} — floated by the assistant"),
        (f"{_OPTION} — floated by the user", f"{_OPTION} — floated by the user"),
    ],
)
def test_parse_canonicalizes_hedge(written: str, stored: str) -> None:
    """A proposed fact is stored with its hedge in the one form the prompt asks for,
    whatever form the model wrote; a fact with no stage keeps its value as written."""
    proposed = {"key": "ci_cache", "value": written, "stage": "proposed"}
    plain = {"key": "ci_cache", "value": written}
    got = _parse_fact_list(json.dumps({"facts": [proposed, plain]}))
    assert [(f.value, f.stage) for f in got] == [(stored, "proposed"), (written, "")]


async def _calls_for_no_facts(
    monkeypatch: pytest.MonkeyPatch, coding_session: bool, *replies: str
) -> ScriptedLLM:
    llm = ScriptedLLM([*replies, '{"facts": []}'], repeat_last=True)
    monkeypatch.setattr(settings, "memory_extract_coverage_sweep_auto_min_uncovered", 0)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    result = await extract_from_messages(
        _MESSAGES,
        operator_policy="",
        judge=False,
        coverage_sweep=False,
        coding_session=coding_session,
    )
    assert result.facts == []
    return llm


@pytest.mark.asyncio
async def test_a_coding_session_with_no_facts_is_not_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = await _calls_for_no_facts(monkeypatch, coding_session=True)
    assert len(llm.calls) == 1
    assert CODING_SESSION_ANCHOR in llm.calls[0].system


@pytest.mark.parametrize(
    "misfire",
    [
        # every fact object discarded: no key
        [json.dumps({"facts": [{"value": "The user deploys from the release branch."}]})] * 2,
        ["not json"],
    ],
)
@pytest.mark.asyncio
async def test_a_coding_session_misfire_is_asked_again_under_the_coding_rules(
    monkeypatch: pytest.MonkeyPatch, misfire: list[str]
) -> None:
    llm = await _calls_for_no_facts(monkeypatch, True, *misfire)
    first, retry = (call.system for call in llm.calls)
    assert retry == first + _CODING_SESSION_RETRY_ADDENDUM


@pytest.mark.asyncio
async def test_a_conversation_with_no_facts_is_still_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = await _calls_for_no_facts(monkeypatch, coding_session=False)
    assert len(llm.calls) == 2
    assert CODING_SESSION_ANCHOR not in llm.calls[0].system


def _capture(
    tags: list[str], instructions: str = "", messages: list[dict[str, object]] | None = None
) -> pipeline_state.WorkflowState:
    return pipeline_state.WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        session_id="s",
        messages=messages or [{"role": "user", "content": "hi"}],
        extra_tags=tags,
        extraction_instructions=instructions,
    )


@pytest.mark.asyncio
async def test_only_a_plugin_session_capture_is_extracted_as_a_coding_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[bool] = []

    async def _extract(messages: list[dict[str, object]], **kw: object) -> ExtractionResult:
        seen.append(bool(kw["coding_session"]))
        return ExtractionResult(
            facts=[],
            llm_result=LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
            prompt_version="v",
        )

    monkeypatch.setattr("server.memory.app.extract.extract_from_messages", _extract)
    for tags, instructions in (
        (["source:claude-code"], ""),
        (["source:codex", "project:x"], ""),
        ([], ""),
        (["crystallized", "from_observation"], TRAJECTORY_EXTRACTION_INSTRUCTIONS),
    ):
        await pipeline._REGISTRY["loom.llm_extract"](_capture(tags, instructions), {})
    assert seen == [True, True, False, False]


@pytest.mark.asyncio
async def test_a_working_session_with_a_list_turn_and_no_facts_makes_one_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _inherit(org: str, namespace: str) -> None:
        return None

    report = "\n".join(
        f"- `step_{i}` in src/app/mod_{i}.py validates its input." for i in range(12)
    )
    messages: list[dict[str, object]] = [
        {"role": role, "content": text}
        for i in range(4)
        for role, text in (("user", f"Carry on with part {i}."), ("assistant", report))
    ]
    llm = ScriptedLLM([json.dumps({"facts": []})], repeat_last=True)
    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", _inherit)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    await pipeline._REGISTRY["loom.llm_extract"](
        _capture(["source:claude-code"], messages=messages), {}
    )
    assert len(llm.calls) == 1
    # The same turns as a conversation: the retry and the sweep follow the first pass.
    await pipeline._REGISTRY["loom.llm_extract"](_capture([], messages=messages), {})
    assert len(llm.calls) == 1 + 3


@pytest.mark.asyncio
async def test_only_a_session_capture_is_verified_by_the_codebase_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = ScriptedLLM([json.dumps({"verdicts": []})], repeat_last=True)
    monkeypatch.setattr(pipeline, "_verify_clients", lambda state: [llm])
    for state in (
        _capture(["source:claude-code"]),
        _capture(["from_observation"], TRAJECTORY_EXTRACTION_INSTRUCTIONS),
    ):
        state.extracted_facts = [{"key": "k", "value": "`a` in src/a.py calls `b` in src/b.py."}]
        await pipeline._REGISTRY["loom.verify_durable"](state, {})
    assert [call.system for call in llm.calls] == [
        durability_verifier.VERIFIER_SESSION_PROMPT,
        durability_verifier.VERIFIER_SYSTEM_PROMPT,
    ]
    assert llm.calls[0].system != llm.calls[1].system


@pytest.mark.parametrize(
    "text",
    [
        "The scoring code without I/O is in server/tracker/domain/dupcheck.py.",
        "`Blueprint.register` is in src/flask/blueprints.py.",
        "The JSON tests are in `tests/test_json.py`",
        "The function `register` is in src/flask/blueprints.py.",
        "The test `test_empty_header` is in tests/test_http.py.",
        "The test helper `make_client` is in tests/conftest.py.",
        "The `make_client` test helper is in tests/conftest.py.",
        "The `test_empty_header` test is in tests/test_http.py.",
    ],
)
def test_a_fact_that_is_one_code_location_is_not_durable(text: str) -> None:
    assert durable_facts.non_durable_class({"value": text}) == "session_action"


@pytest.mark.parametrize(
    "text",
    [
        "`DefaultJSONProvider` in src/flask/json/provider.py serializes other types through "
        "`_default` in the same file, and its docstring lists the supported types, which has "
        "to be kept in sync with `_default`. The JSON tests are in tests/test_json.py.",
        "`send` in src/client.py is the only caller of `backoff` whose tests are in "
        "tests/test_backoff.py.",
        "The tests that constrain `_default` in src/flask/json/provider.py are in "
        "tests/test_json.py.",
        "`send` is the only caller of `backoff` whose tests are in tests/test_backoff.py.",
        "The tests for `_default` are in tests/test_json.py.",
        "`_default`'s tests are in tests/test_json.py.",
        "The tests that cover `_default` live in tests/test_json.py.",
        "`_default`'s unit tests are in tests/test_json.py.",
        "`_default` tests are in tests/test_json.py.",
        "The `_default` unit tests live in tests/test_json.py.",
        "The handler lives in server/x.py and takes the key lock before it reads.",
    ],
)
def test_a_claim_that_also_says_where_a_definition_is_may_be_durable(text: str) -> None:
    assert durable_facts.non_durable_class({"value": text}) is None


@pytest.mark.asyncio
async def test_a_coding_capture_fact_is_not_stored_as_a_constraint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor's `constraint` tag on a fact of a session capture or a trajectory
    replay does not make the row a rule printed whole and first for its files. A
    conversation's fact keeps the tag, and so does a capture whose caller sent it."""
    stored: list[list[str]] = []

    async def bulk(input: MemoryBulkSetInput, **_kw: Any) -> object:
        stored.extend(list(e.tags) for e in input.entries)
        return SimpleNamespace(written=[], stage_ms={})

    async def never_newest_wins(state: object) -> bool:
        return False

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    monkeypatch.setattr(pipeline, "_newest_wins", never_newest_wins)

    async def tags_of(extra: list[str], fact_tags: list[str], instructions: str = "") -> list[str]:
        stored.clear()
        state = _capture(extra, instructions)
        state.extracted_facts = [
            {
                "key": "binder_version_cache",
                "value": "`Binder.version` keys a cache.",
                "tags": fact_tags,
            }
        ]
        await pipeline._step_bulk_write(state, {})
        (tags,) = stored
        return tags

    session = await tags_of(["source:claude-code"], ["code", "constraint"])
    assert "code" in session
    assert "constraint" not in session
    replay = ["crystallized", "from_observation"]
    assert "constraint" not in await tags_of(
        replay, ["code", "constraint"], TRAJECTORY_EXTRACTION_INSTRUCTIONS
    )
    assert "constraint" in await tags_of(["topic:life"], ["diet", "constraint"])
    assert "constraint" in await tags_of(["source:codex", "constraint"], ["code", "constraint"])


@pytest.mark.parametrize(
    ("extra", "fact_tags", "stage", "expected"),
    [
        # A session capture's proposed fact is a decision tagged as proposed (FR9).
        (
            ["source:claude-code"],
            ["ci"],
            "proposed",
            (
                "decision",
                [
                    "ci",
                    "source:claude-code",
                    "source_role:assistant",
                    "decision",
                    "decision:proposed",
                ],
            ),
        ),
        # A proposed preference is a decision too; its own tags stay.
        (
            ["source:codex"],
            ["preference", "preference:editor"],
            "proposed",
            (
                "decision",
                [
                    "preference",
                    "preference:editor",
                    "source:codex",
                    "source_role:assistant",
                    "decision",
                    "decision:proposed",
                ],
            ),
        ),
        # Decided facts keep today's tags and type.
        (
            ["source:claude-code"],
            ["ci"],
            "",
            ("semantic", ["ci", "source:claude-code", "source_role:assistant"]),
        ),
        (
            ["source:claude-code"],
            ["preference", "decision"],
            "",
            (
                "preference",
                ["preference", "decision", "source:claude-code", "source_role:assistant"],
            ),
        ),
        (
            ["source:claude-code"],
            ["decision", "constraint"],
            "",
            ("decision", ["decision", "source:claude-code", "source_role:assistant"]),
        ),
        # A conversation capture never reads the stage.
        (
            ["topic:life"],
            ["diet", "constraint"],
            "proposed",
            ("semantic", ["diet", "constraint", "topic:life", "source_role:assistant"]),
        ),
        # Nor does a trajectory replay.
        (
            ["from_observation"],
            ["code"],
            "proposed",
            ("semantic", ["code", "from_observation", "source_role:assistant"]),
        ),
    ],
)
def test_fact_row_types_and_tags_a_fact_as_the_write_does(
    extra: list[str], fact_tags: list[str], stage: str, expected: tuple[str, list[str]]
) -> None:
    instructions = TRAJECTORY_EXTRACTION_INSTRUCTIONS if "from_observation" in extra else ""
    state = _capture(
        extra,
        instructions,
        messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "idea"}],
    )
    fact = {
        "key": "k",
        "value": "v",
        "tags": fact_tags,
        "stage": stage,
        "source_message_indices": [1],
    }
    assert pipeline._fact_row(state, fact) == expected


@pytest.mark.asyncio
async def test_a_proposed_fact_moves_only_its_tags_and_type_on_the_written_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write-path rule: the entry a session capture writes for a proposed fact equals the
    one for the same fact undecorated in every field but `tags` and `memory_type`; a
    conversation capture writes both the same."""
    entries: list[Any] = []

    async def bulk(input: MemoryBulkSetInput, **_kw: Any) -> object:
        entries.extend(input.entries)
        return SimpleNamespace(written=[], stage_ms={})

    async def never_newest_wins(state: object) -> bool:
        return False

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    monkeypatch.setattr(pipeline, "_newest_wins", never_newest_wins)

    async def entry(extra: list[str], stage: str) -> dict[str, Any]:
        entries.clear()
        state = _capture(
            extra,
            messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "x"}],
        )
        state.extracted_facts = [
            {
                "key": "ci_cache",
                "value": "Move CI caching to a Redis sidecar — floated by the assistant",
                "tags": ["ci"],
                "entities": ["redis"],
                "topics": ["ci caching"],
                "source_message_indices": [1],
                "stage": stage,
            }
        ]
        await pipeline._step_bulk_write(state, {})
        (written,) = entries
        return written.model_dump()

    decided = await entry(["source:claude-code"], "")
    proposed = await entry(["source:claude-code"], "proposed")
    moved = {k for k in decided if decided[k] != proposed[k]}
    assert moved == {"tags", "memory_type"}
    assert (decided["memory_type"], proposed["memory_type"]) == ("semantic", "decision")
    assert proposed["tags"] == [*decided["tags"], "decision", "decision:proposed"]
    assert await entry(["topic:life"], "proposed") == await entry(["topic:life"], "")
