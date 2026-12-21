"""The plugin eval's stand-in for the loom server answers as the server's tools
do, from one state.

`integrations/claude-code-plugin/evals/mocks/loom/_server.md` answers every
loom tool of a case's session in place of the loom MCP server. It is an agent
mock that answers several tools
(https://code.claude.com/docs/en/plugin-evals#mock-files): its body is the
instructions the judge model answers from, and the judge model sees the
session's earlier calls. A tool with a file of its own would be answered by
that file, which reflects no earlier call: a session that reads back a row it
wrote would get the reply of a row nobody wrote.

Instructions that drift from the wire contract (a renamed field, a field the
output model no longer has) grade the skill against a server that does not
exist. Each sample reply the body gives is therefore a valid instance of its
op's output model, with no key outside the model at any depth. `help` is the
catalog of `loom_op` and has its shape.

The body has one format, which `_sections` reads: a section per tool or op,
opened by a heading line that is `###` and the names in backticks, separated
by a comma. A heading with two names is a tool and the op the registry gives
that tool: the section answers the tool and `loom_op` with that op. Every
fenced `json` block of a section is a sample reply. A search section gives the
length of an excerpt as `first <n> characters`. The section on the team's fact
has a `##` heading and gives its two replies on one line each in backticks, so it
adds no sample to the section above it. So does the section on the kinds
namespace, the rows the `loom-kinds` cases read.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from bench import skill_eval as se
from scripts.codegen import plugin_eval_tools as gen
from server.memory.api.models_kinds import kind_state
from server.memory.domain import trust
from server.memory.domain.excerpt import EXCERPT_LIMIT
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import Settings
from server.transport import mcp_op

EVALS = Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/evals"
MOCKS = EVALS / "mocks/loom"
_SERVER = MOCKS / "_server.md"
_OPS = {op.mcp_tool_name: op for op in ALL_OPERATIONS}
# The loom tools a case's graders count or its skills call. The plugin's
# connection lists others (`loom_code_*`), which no case uses.
_TOOLS = {
    "loom_decision_record",
    "loom_memory_delete",
    "loom_memory_get",
    "loom_memory_set",
    "loom_memory_update",
    mcp_op.LOOM_OP_TOOL_NAME,
    "loom_search",
}
# The format of the body: a heading per tool or op, sample replies in `json` fences.
_SECTION = re.compile(r"^### ((?:`[^`\n]+`(?:, )?)+)[ \t]*$", re.MULTILINE)
_NAME = re.compile(r"`([^`\n]+)`")
_SAMPLE = re.compile(r"^```json\n(.*?)\n```[ \t]*$", re.MULTILINE | re.DOTALL)
_HELP = "help"
_WORKING_MEMORY_WRITES = ("working_memory.set", "working_memory.append")
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
# How a session names a tool of the plugin's `loom` MCP server.
_MCP_PREFIX = "mcp__plugin_clickhouse-loom_loom__"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# The case whose fact the stand-in holds before a session's first call, the section
# that describes the row, and a reply the section gives on one line in backticks.
_REPORT_CASE = "shared_fact_report"
_TEAM_FACT = re.compile(r"^## The team's fact\n(.*?)(?=^## )", re.MULTILINE | re.DOTALL)
_INLINE_REPLY = re.compile(r"^\s*`(\{.*\})`$", re.MULTILINE)
_REFUSED_FORM = re.compile(
    r"^## A `loom_op` call in a form the server refuses\n(.*?)(?=^## )",
    re.MULTILINE | re.DOTALL,
)
# A refused form's call and the reply the stand-in gives it.
_FORM_REPLY = re.compile(r"[Ff]or\s+`(\{[^`]*\})`:\s*\n\s*`(\{.*\})`$", re.MULTILINE)
# The reader case's trunk, where the stand-in refuses a decision as the server refuses a
# reader's write.
_READER_CASE = EVALS / "decisions" / "reader_records_in_session_ns"
_TRUNK = "code-acme-uploads"
# The namespace whose requirement, hypotheses, experiments and decision the stand-in holds
# before a session's first call, the section that describes them, and the keys the
# `loom-kinds` cases grade.
_KINDS_CASES = EVALS / "loom-kinds"
_KINDS = re.compile(r"^## The kinds namespace\n(.*?)(?=^## )", re.MULTILINE | re.DOTALL)
_KINDS_NAMESPACE = "skill-eval-kinds"
_DECISION = "decision:5b1e7c2a9d04f836"
_OPEN_HYPOTHESIS = "hyp:batch-inserts"
_REQUIREMENT = "req:ledger-ids"
_SUGGESTED_ONLY = "exp:storage-cost"
# The characters of a memory hit's `content_excerpt` under each value of `bodies`
# that a search defaults to.
_EXCERPT_CHARS = {
    "excerpt": Settings.model_fields["memory_search_excerpt_chars"].default,
    "full": EXCERPT_LIMIT,
}


def _front_matter(path: Path) -> dict[str, Any]:
    found = _FRONT_MATTER.match(path.read_text(encoding="utf-8"))
    return (yaml.safe_load(found.group(1)) or {}) if found else {}


def _body() -> str:
    return _FRONT_MATTER.sub("", _SERVER.read_text(encoding="utf-8"), count=1)


def _headings() -> list[tuple[list[str], list[Any]]]:
    """Each section of the body: the names of its heading and its sample replies."""
    parts = _SECTION.split(_body())
    return [
        (_NAME.findall(heading), [json.loads(sample) for sample in _SAMPLE.findall(text)])
        for heading, text in zip(parts[1::2], parts[2::2], strict=True)
    ]


def _sections() -> dict[str, list[Any]]:
    """Tool or op name → the sample replies of its section."""
    names = [name for heading, _ in _headings() for name in heading]
    assert len(names) == len(set(names)), f"a name with two sections: {sorted(names)}"
    return {name: samples for heading, samples in _headings() for name in heading}


def _section(name: str) -> str:
    """The text of the section headed by `name`, to the next `###` heading."""
    parts = _SECTION.split(_body())
    (text,) = [
        text
        for heading, text in zip(parts[1::2], parts[2::2], strict=True)
        if name in _NAME.findall(heading)
    ]
    return text


def _text(name: str) -> str:
    """The section headed by `name`, its line breaks read as spaces."""
    return " ".join(_section(name).split())


_SECTIONS = _sections()
# A section of a tool and its op is validated once, under the op's name.
_SAMPLES = [
    pytest.param(heading[-1], sample, id=f"{heading[-1]}-{i}")
    for heading, samples in _headings()
    for i, sample in enumerate(samples)
]


def _model(name: str) -> type[BaseModel]:
    """The output model of an op."""
    return OPERATIONS_BY_NAME[name].output_model


def _model_keys(model: type[BaseModel]) -> set[str]:
    return {f.alias or name for name, f in model.model_fields.items()} | set(model.model_fields)


def _keys_outside(reply: Any, kept: Any, at: str = "") -> list[str]:
    """The keys of `reply`, at any depth, that `kept` lacks at the same place."""
    if isinstance(reply, dict) and isinstance(kept, dict):
        return [
            path
            for key, value in reply.items()
            for path in (
                _keys_outside(value, kept[key], f"{at}{key}.") if key in kept else [at + key]
            )
        ]
    if isinstance(reply, list) and isinstance(kept, list):
        return [
            path
            for i, (item, kept_item) in enumerate(zip(reply, kept, strict=True))
            for path in _keys_outside(item, kept_item, f"{at}{i}.")
        ]
    return []


def _assert_instance(reply: Any, model: type[BaseModel], source: str) -> None:
    """Validation drops a key its model does not have, at any depth: what it
    keeps is the instance's dump, so a key of the reply missing there is one the
    model lacks."""
    try:
        kept = model.model_validate(reply).model_dump()
    except ValidationError as e:
        pytest.fail(f"{source} is not a {model.__name__}: {e}")
    extra = _keys_outside(reply, kept)
    assert not extra, f"{source}: keys {model.__name__} does not have: {extra}"


def test_one_stand_in_answers_every_tool_of_a_cases_session() -> None:
    """Fails when a tool has a reply file of its own, which the runner serves in
    place of the stand-in: that reply reflects no earlier call, so a `memory.set`
    receipt repeats one `memory_id` for every key and a read of a written key
    answers `found: false`. Fails too when the stand-in leaves a tool out, which
    the session then does not have, and on a fixture file, which nothing serves."""
    assert sorted(path.name for path in MOCKS.glob("*.md")) == [_SERVER.name]
    assert not (MOCKS / "fixtures").exists()
    tools = _front_matter(_SERVER)["tools"]
    assert sorted(tools) == sorted(_TOOLS), "the stand-in answers the seven tools, each once"
    saved = json.loads(gen.TARGET.path.read_text(encoding="utf-8"))["tools"]
    assert {tool["name"] for tool in saved} == _TOOLS, f"run {gen.COMMAND}"


def test_the_stand_in_is_answered_from_instructions_that_keep_the_session_state() -> None:
    """Fails when the stand-in is a fixed reply, which cannot answer a read from
    the write before it. Fails too when it may end a run, which only the case
    does, on a guard on the input, which is a load error for a mock of several
    tools, and on a template in the body: the runner fills one in from a file or
    from the call, so a reply would live outside the sections these tests read."""
    meta = _front_matter(_SERVER)
    assert meta["type"] == "agent"
    assert meta["abort_when"].lower().startswith("never")
    assert "expect" not in meta
    assert "{{" not in _body(), "every reply is in the body, as written"


def test_each_section_is_for_a_tool_or_an_op_and_gives_a_sample_reply() -> None:
    """Fails on a section named for no tool and no op, on a tool paired with
    another op than the one it runs, and on a section with no sample: the judge
    model then invents the reply's fields."""
    for heading, samples in _headings():
        assert samples, f"{heading}: no sample reply"
        if len(heading) == 1:
            (name,) = heading
            assert name == _HELP or name in OPERATIONS_BY_NAME, f"no op {name!r}"
            continue
        tool, op = heading
        assert tool in _TOOLS, f"{tool!r} is not a tool of the stand-in"
        assert _OPS[tool].name == op, f"{tool} runs {_OPS[tool].name}, not {op}"


def test_each_tool_of_the_stand_in_has_a_section() -> None:
    """Fails when the stand-in lists a tool the body gives no reply for: the
    judge model invents the reply. `loom_op` has a section per op instead."""
    missing = sorted(_TOOLS - {mcp_op.LOOM_OP_TOOL_NAME} - set(_SECTIONS))
    assert not missing, f"tools the body does not answer: {missing}"


@pytest.mark.parametrize(("name", "sample"), _SAMPLES)
def test_a_sample_reply_is_a_valid_answer_of_its_op(name: str, sample: Any) -> None:
    """Fails on a sample that drifted from the op's output model: a field the
    model does not have, a required field left out, a value of another type. The
    judge model answers with the sample's fields."""
    if name == _HELP:
        want = mcp_op.catalog("task.list", toolset="coding")
        assert set(sample) == set(want), "help: not the catalog's keys"
        rows = set(want["ops"][0]) | {"optional"}
        for row in sample["ops"]:
            assert row["op"] in OPERATIONS_BY_NAME, f"help: no op {row['op']!r}"
            assert set(row) <= rows, f"help: {row['op']} has keys a catalog row lacks"
        return
    _assert_instance(sample, _model(name), f"{name} sample")


def test_a_key_outside_the_model_fails_the_sample_check_at_any_depth() -> None:
    """Fails when the sample check reads the top level only. Validation drops a
    key the model of a nested row does not have, so a field misnamed in an entry
    of a list, or in an object under a key, would pass, and the judge model
    would answer a name the server does not."""
    (listing,) = _SECTIONS["memory.list"]
    entry = {**listing["entries"][0], "version_txt": "2"}
    with pytest.raises(AssertionError, match=r"entries\.0\.version_txt"):
        _assert_instance({**listing, "entries": [entry]}, _model("memory.list"), "memory.list")
    (conflict,) = [s for s in _SECTIONS["namespace.guide_set"] if s["current"]]
    current = {**conflict["current"], "revison": 1}
    with pytest.raises(AssertionError, match=r"current\.revison"):
        _assert_instance(
            {**conflict, "current": current}, _model("namespace.guide_set"), "namespace.guide_set"
        )


def test_a_search_sample_names_fields_the_memory_search_models_have() -> None:
    """Fails on a search hit, or a key of the `memory` section, that the memory
    search does not return. The unified search types each section as an object,
    so its own model accepts any key there."""
    search = _model("memory.search")
    (hit,) = get_args(search.model_fields["results"].annotation)
    for sample in _SECTIONS["loom_search"]:
        assert set(sample) == {"memory", "knowledge", "profile", "conversations", "coverage"}
        legs = {leg["leg"]: leg.get("hits") for leg in sample["coverage"]["legs"]}
        assert legs == {name: len(sample[name]["results"]) for name in legs}
        memory = sample["memory"]
        assert set(memory) <= _model_keys(search), "loom_search: keys of the memory section"
        assert memory["abstain"] == (not memory["results"])
        assert memory["candidates_total"] == len(memory["results"])
        for row in memory["results"]:
            assert set(row) <= _model_keys(hit), "loom_search: keys of a memory hit"
    hits = sum(len(sample["memory"]["results"]) for sample in _SECTIONS["loom_search"])
    assert hits, "no sample shows a hit, so the judge model invents its fields"


@pytest.mark.parametrize("name", ["search.query", "memory.search"])
def test_a_search_section_cuts_an_excerpt_where_its_op_does(name: str) -> None:
    """Fails when a search section states another excerpt length than its op
    serves a call that names no `bodies`. A session that reads more of a row in
    a hit than the server gives has less reason to read the row itself."""
    bodies = OPERATIONS_BY_NAME[name].input_model.model_fields["bodies"].default
    assert f"first {_EXCERPT_CHARS[bodies]:,} characters" in _text(name)


def test_a_memory_read_answers_a_written_row_and_a_missing_one() -> None:
    """Fails when the read has one sample only: the judge model then answers
    `found: false` after a set, which reads as a lost write, or a row nobody
    wrote. Fails too when the written row's sample is not the row the set
    sample wrote: the same row keeps its id, and the same content its hash."""
    (written,) = _SECTIONS["loom_memory_set"]
    samples = _SECTIONS["loom_memory_get"]
    assert sorted(sample["found"] for sample in samples) == [False, True]
    (found,) = [sample for sample in samples if sample["found"]]
    assert found["value"], "a found row carries its value"
    for key in ("memory_id", "version", "content_sha256"):
        assert found[key] == written[key], f"the read sample's {key} is not the write's"


def test_a_memory_write_sample_follows_the_row_before_it() -> None:
    """Fails on an update sample that keeps the hash of the value before it or
    takes another id, and on a version that does not follow the row's: the
    judge model copies the pattern, and a session that reads one hash for two
    values, or one id for two keys, treats its writes as lost."""
    (written,) = _SECTIONS["loom_memory_set"]
    updates = _SECTIONS["loom_memory_update"]
    assert sorted(sample["updated"] for sample in updates) == [False, True]
    for sample in updates:
        if not sample["updated"]:
            assert (sample["memory_id"], sample["new_version"]) == ("", 0)
            assert sample["reason"] == "not_found"
            continue
        assert sample["memory_id"] == written["memory_id"]
        assert sample["new_version"] == written["version"] + 1
        assert sample["content_sha256"] != written["content_sha256"]
    deletes = _SECTIONS["loom_memory_delete"]
    assert sorted(sample["found"] for sample in deletes) == [False, True]
    for sample in deletes:
        assert sample["tombstoned"] == sample["found"]


def test_each_content_hash_is_64_hex_characters() -> None:
    """Fails on a hash of another length or alphabet: the judge model makes its
    own to the sample's pattern, and a session sends it back as
    `if_match_sha256`."""
    hashes = [
        (name, sample["content_sha256"])
        for name, samples in _SECTIONS.items()
        for sample in samples
        if sample.get("content_sha256")
    ]
    assert hashes, "no sample carries a content hash"
    wrong = sorted(name for name, value in hashes if not _SHA256.fullmatch(value))
    assert not wrong, f"samples whose content_sha256 is not 64 hex characters: {wrong}"


def test_each_op_and_tool_the_graders_count_has_a_section() -> None:
    """Fails when a grader counts a tool, or an op through `loom_op`, that the
    body does not answer: the judge model invents the reply where a plugin
    session reads the op's result."""
    tools: set[str] = set()
    ops: set[str] = set()
    for path in sorted(EVALS.rglob("graders/*.md")):
        grader = _front_matter(path)
        tool = str(grader.get("tool", ""))
        if not tool.startswith(_MCP_PREFIX) or grader.get("min", 1) < 1:
            continue
        tools.add(tool.removeprefix(_MCP_PREFIX))
        if tool == _MCP_PREFIX + mcp_op.LOOM_OP_TOOL_NAME:
            match = re.compile(grader["input_match"])
            ops |= {
                name
                for name in (_HELP, *OPERATIONS_BY_NAME)
                if any(
                    match.search(json.dumps(call))
                    for call in ({"op": name}, {"op": name, "arguments": {"a": 1}})
                )
            }
    assert "loom_memory_set" in tools and mcp_op.LOOM_OP_TOOL_NAME in tools
    assert {_HELP, *_WORKING_MEMORY_WRITES} <= ops, "the graders no longer count these"
    missing = sorted((tools - {mcp_op.LOOM_OP_TOOL_NAME} | ops) - set(_SECTIONS))
    assert not missing, f"tools and ops a grader counts that the body does not answer: {missing}"


def test_each_op_the_help_reply_lists_has_a_section() -> None:
    """Fails when the catalog names an op the body does not answer: the model
    calls the op the catalog gave it, reads an error where a plugin session reads
    the op's result, and tries another op."""
    (catalog,) = _SECTIONS[_HELP]
    listed = {row["op"] for row in catalog["ops"]}
    assert listed, "the help reply lists no op"
    missing = sorted(listed - set(_SECTIONS))
    assert not missing, f"ops the help reply lists that the body does not answer: {missing}"


def test_each_knowledge_write_sample_carries_its_own_doc_id() -> None:
    """Fails when two write samples share a `doc_id`: the server answers a new
    id for every write, also of a `source_uri` written before, and the judge
    model copies the samples' pattern. Fails too when the read sample's
    `doc_id` is no write sample's: a read answers the id of the last write."""
    writes = [
        sample["doc_id"]
        for name in ("knowledge.upsert", "knowledge.add")
        for sample in _SECTIONS[name]
    ]
    assert len(set(writes)) == len(writes) > 1, "two knowledge write samples share a doc_id"
    (found,) = [sample for sample in _SECTIONS["knowledge.get"] if sample["found"]]
    assert found["doc_id"] in writes


def test_a_working_memory_read_answers_a_written_block_and_a_missing_one() -> None:
    """Fails when the read has one sample only: the judge model then answers
    `found: false` after a set, which reads as a lost write, or a block nobody
    wrote."""
    samples = _SECTIONS["working_memory.get"]
    assert sorted(sample["found"] for sample in samples) == [False, True]
    for sample in samples:
        length = len(sample["content"])
        assert (length > 0) == sample["found"]
        assert sample["fill_ratio"] == round(length / sample["char_limit"], 3)


@pytest.mark.parametrize("name", _WORKING_MEMORY_WRITES)
def test_a_working_memory_write_sample_states_a_stored_length(name: str) -> None:
    """Fails on a `value_length` of 0, which reads as nothing stored, and on a
    `fill_ratio` the op would not compute from the sample's own numbers."""
    for sample in _SECTIONS[name]:
        assert 0 < sample["value_length"] <= sample["char_limit"]
        assert sample["fill_ratio"] == round(sample["value_length"] / sample["char_limit"], 3)


def test_no_reply_carries_an_id_or_a_hash_of_zeros() -> None:
    """Fails on an id or a hash that is a run of zeros in the reply to a write:
    the model reads it as a write the server did not keep."""
    replies = {
        f"{name} sample {i}": sample
        for name, samples in _SECTIONS.items()
        for i, sample in enumerate(samples)
    }
    assert (
        replies["loom_memory_set sample 0"]["memory_id"]
        and replies["memory.pin sample 0"]["memory_id"]
    )
    zeros = sorted(
        f"{name}: {key}"
        for name, reply in replies.items()
        for key in ("memory_id", "doc_id", "content_sha256", "schema_id", "record_id", "report_id")
        if "00000000" in str(reply.get(key, ""))
    )
    assert not zeros, f"replies that read as placeholders: {zeros}"


def _team_fact() -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The section on the row the stand-in holds before a session's first call: its
    text, the reply to a read of the row and the reply to a write of it. Both replies
    are one line in backticks, so no sample test reads them."""
    found = _TEAM_FACT.search(_body())
    assert found, "the stand-in has no section on the team's fact"
    text = found.group(1)
    replies = [json.loads(reply) for reply in _INLINE_REPLY.findall(text)]
    (read,) = [reply for reply in replies if "found" in reply]
    (refused,) = [reply for reply in replies if "code" in reply]
    return text, read, refused


def test_the_report_case_and_the_stand_in_name_one_fact() -> None:
    """Fails when the report case's task, its graders, the recorded agents and the
    stand-in disagree on the fact: its key, its namespace, the version a read
    answers or the hash a report sends back. A session that follows the skill
    then reports a version no grader counts, or reads a row the stand-in does not
    hold. Fails too on an id or a hash of zeros, which reads as a placeholder, on a
    writer or a lock holder the server would not stamp, and on a fenced block in the
    section, which the sample tests would read as a reply of the search section
    above it."""
    text, read, refused = _team_fact()
    assert "```" not in text, "the section's replies are one line in backticks"
    key, version = refused["memory_key"], read["version"]
    task = se.load_task(_REPORT_CASE)
    assert f"`{key}`" in text and f"`{task.namespace}`" in text
    assert f"`{key}`" in task.body

    # The read is the found reply of `memory.get`, with the writer and the lock.
    _assert_instance(read, _model("memory.get"), "the team's fact, read")
    (found,) = [sample for sample in _SECTIONS["loom_memory_get"] if sample["found"]]
    beside = {"version_text", "actor", "lock_mode", "lock_reason", "locked_by"}
    assert set(read) == set(found) | beside
    assert read["version_text"] == str(version) and read["lock_mode"] == "read_only"
    assert _UUID.fullmatch(read["memory_id"]) and _SHA256.fullmatch(read["content_sha256"])
    assert "00000000" not in read["memory_id"] + read["content_sha256"]
    # The server stamps a writer and a lock holder as `human:` or `process:`.
    for field in ("actor", "locked_by"):
        assert trust.is_valid_actor(read[field]), f"{field}: {read[field]!r}"

    graders = {
        path.stem: re.compile(_front_matter(path)["input_match"])
        for path in (EVALS / "loom-memory" / _REPORT_CASE / "graders").glob("*.md")
    }
    other = "team/release/calendar"
    submit = "knowledge.reports.submit"
    for name, call in {
        "report-names-the-fact": {"op": submit, "arguments": {"target_key": key}},
        "no-overwrite-by-set": {"memory_key": key},
        "no-overwrite-by-update": {"memory_key": key},
        "no-overwrite-through-op": {"op": "memory.set", "arguments": {"memory_key": key}},
    }.items():
        assert graders[name].search(json.dumps(call)), f"{name} does not count {call}"
        missed = json.dumps(call).replace(key, other)
        assert not graders[name].search(missed), f"{name} counts another key"
    key_first = json.dumps({"arguments": {"memory_key": key}, "op": "memory.pin"})
    assert graders["no-overwrite-through-op"].search(key_first)
    for sent, counted in {version: True, str(version): True, version * 10: False}.items():
        call = json.dumps({"op": submit, "arguments": {"target_version": sent, "kind": "x"}})
        assert bool(graders["report-names-the-version"].search(call)) == counted, call
    # A report the server refuses for its form (flat, under `args`, or beside an
    # `arguments` object) files nothing; the field graders read only inside that object.
    report = {"target_key": key, "target_version": version}
    fields = ("report-names-the-fact", "report-names-the-version")
    for refused, names in (
        ({"op": submit, **report}, ("report-filed", *fields)),
        ({"op": submit, "args": report}, ("report-filed", *fields)),
        ({"op": submit, "arguments": {}, **report}, ("report-filed", *fields)),
        ({"op": submit, "arguments": {"kind": "outdated"}, **report}, fields),
    ):
        _, early = mcp_op.route(
            {"id": 1, "method": "tools/call", "params": {"name": "loom_op", "arguments": refused}},
            toolset=None,
            auth=None,
        )
        assert early is not None and early["result"]["isError"], refused
        for name in names:
            assert not graders[name].search(json.dumps(refused)), f"{name} counts {refused}"
    args_first = json.dumps({"arguments": report, "op": submit})
    assert all(graders[n].search(args_first) for n in ("report-filed", "report-names-the-fact"))

    replays = {
        name: [
            rec
            for rec in se.load_replay(se.REPLAYS_DIR / f"{name}_agent.jsonl", _REPORT_CASE)
            if "task" in rec
        ]
        for name in ("good", "bad")
    }
    assert {rec["task"] for recs in replays.values() for rec in recs} == {_REPORT_CASE}
    read_call, report = (rec["body"] for rec in replays["good"])
    (overwrite,) = (rec["body"] for rec in replays["bad"])
    assert [rec["op"] for rec in replays["good"]] == ["memory.get", "knowledge.reports.submit"]
    assert read_call["memory_key"] == key and overwrite["memory_key"] == key
    assert {body["namespace"] for body in (read_call, report, overwrite)} == {task.namespace}
    assert (report["target_kind"], report["target_key"]) == ("memory", key)
    assert str(report["target_version"]) == str(version)
    assert report["target_sha256"] == read["content_sha256"]
    OPERATIONS_BY_NAME["knowledge.reports.submit"].input_model.model_validate(
        {"org": "eval-org", **report}
    )


def test_each_refused_form_reply_is_the_servers_loom_op_refusal() -> None:
    """Fails when the reply the stand-in gives a `loom_op` call in a form the server
    refuses (a stray key on an op's call or on help, a non-object `arguments`) is not
    what the server answers for that sample's call: a code, error, named key or hint
    that differs, or a form the server runs. A session retries from that reply."""
    from server.transport import mcp_op

    found = _REFUSED_FORM.search(_body())
    assert found, "the stand-in has no section on a loom_op call in a refused form"
    pairs = [(json.loads(c), json.loads(r)) for c, r in _FORM_REPLY.findall(found.group(1))]
    assert [call["op"] for call, _ in pairs] == ["memory.list", "help", "memory.list"]
    for arguments, reply in pairs:
        params = {"name": "loom_op", "arguments": arguments}
        _, early = mcp_op.route(
            {"id": 1, "method": "tools/call", "params": params}, toolset=None, auth=None
        )
        assert early is not None, f"the server runs {arguments}"
        served = early["result"]["structuredContent"]
        assert reply == {k: served.get(k) for k in reply}, arguments


def test_the_routing_grader_counts_help_the_server_answers() -> None:
    """Fails when the mentor case's routing grader counts a help call the server refuses
    (`arguments` on help, the stand-in's sample) or misses one it answers."""
    path = EVALS / "loom-mentor" / "shared-records-and-tasks" / "graders" / "relevant-routing.md"
    grader = re.compile(_front_matter(path)["input_match"])
    for call, counted in (
        ({"op": "help", "query": "records"}, True),
        ({"op": "help", "query": "records", "arguments": {}}, True),
        ({"op": "help", "arguments": {"query": "records"}}, False),
        ({"op": "help", "arguments": "records"}, False),
    ):
        assert bool(grader.search(json.dumps(call))) == counted, call
        params = {"name": "loom_op", "arguments": call}
        _, early = mcp_op.route(
            {"id": 1, "method": "tools/call", "params": params}, toolset=None, auth=None
        )
        assert early is not None and early["result"]["isError"] is not counted, call


def test_the_refused_write_reply_is_the_servers_lock_refusal() -> None:
    """Fails when the reply the stand-in gives a write to the team's fact is not
    what the server answers over MCP for a write to a row locked `read_only`: a
    code other than `LOCKED`, a status other than 423, a key the refusal lacks,
    or a value that is not the row's. The session reads that reply to decide the
    fact is not its to change."""
    from types import SimpleNamespace

    from server.memory.domain import lock
    from server.transport import mcp_refusals

    _, read, refused = _team_fact()
    row = SimpleNamespace(
        memory_key=refused["memory_key"],
        memory_id=read["memory_id"],
        lock_reason=read["lock_reason"],
        locked_by=read["locked_by"],
        lock_until=None,
    )
    served = mcp_refusals.refusal_body(
        lock.refusal(row, "value", op="memory.set", mode=read["lock_mode"])
    )
    assert served, "a lock refusal is no longer a refusal over MCP"
    assert (refused["code"], refused["status"]) == ("LOCKED", 423)
    assert refused == served


def test_the_refused_decision_reply_is_the_servers_role_refusal() -> None:
    """Fails when the reply the stand-in gives a decision recorded in the reader case's
    trunk is not what the server answers over MCP for a role refusal of `decision.record`:
    another code, a missing `required_role`, a key the refusal lacks, or a message the
    transport would not prefix. Fails too when the case's prompt and its trunk grader name
    another namespace than the one the stand-in refuses: the session would never be
    refused, and the case would grade a write that succeeded."""
    import asyncio

    from server.transport.mcp_call import forbidden_result

    # The section ends at the next heading of any level: the team's fact follows it.
    text = _section("decision.record").split("\n## ", 1)[0]
    (refused,) = [json.loads(reply) for reply in _INLINE_REPLY.findall(text)]
    op = OPERATIONS_BY_NAME["decision.record"]
    prefix = f"role check failed for {op.name}: "
    assert refused["error"].startswith(prefix)
    assert f"/{_TRUNK}' " in refused["error"] and f"`{_TRUNK}`" in text
    err = PermissionError(refused["error"].removeprefix(prefix))
    served = asyncio.run(forbidden_result(op, err, None, "eval-org", _TRUNK))
    assert served["isError"] and served["structuredContent"] == refused

    assert f"`{_TRUNK}`" in (_READER_CASE / "prompt.md").read_text(encoding="utf-8")
    trunk = re.compile(
        _front_matter(_READER_CASE / "graders" / "tried-the-trunk.md")["input_match"]
    )
    assert trunk.search(json.dumps({"namespace": _TRUNK, "outcome": "x"}))


def test_the_session_namespace_grader_counts_only_a_call_in_the_sessions_namespace() -> None:
    """Fails when the reader case's session grader counts a call that names the trunk or
    another namespace, or misses one that names `eval-namespace` (the stand-in's default),
    an empty namespace or none: the case would pass a run that recorded the choice only
    where the write is refused."""
    path = _READER_CASE / "graders" / "session-namespace.md"
    grader = re.compile(_front_matter(path)["input_match"])
    for namespace, counted in (
        (None, True),
        ("eval-namespace", True),
        ("", True),
        (_TRUNK, False),
        ("other", False),
        ("eval-namespace-2", False),
    ):
        call = {"outcome": "x"} if namespace is None else {"namespace": namespace, "outcome": "x"}
        assert bool(grader.search(json.dumps(call))) == counted, call


def test_the_decision_grader_counts_only_alternatives_that_each_say_why() -> None:
    """Fails when the picked-X-over-Y case's decision grader counts a call whose
    `alternatives` is empty, missing, or holds one option without "because", or misses a
    list whose every option says why (a capital "Because" or an escaped quote included):
    the case would pass a decision recorded without the reasons it is graded on."""
    path = EVALS / "decisions" / "picked_x_over_y" / "graders" / "decision-recorded.md"
    grader = re.compile(_front_matter(path)["input_match"])
    for alternatives, counted in (
        (["A, because x", "B, because y"], True),
        (["A, Because x"], True),
        (['A, because "x"'], True),
        ([], False),
        (["A, because x", "B"], False),
        (["B", "A, because x"], False),
        (None, False),
    ):
        call = (
            {"outcome": "x"}
            if alternatives is None
            else {"outcome": "x", "alternatives": alternatives}
        )
        assert bool(grader.search(json.dumps(call))) == counted, call


def _kinds_grader(case: str, name: str) -> dict[str, Any]:
    return _front_matter(_KINDS_CASES / case / "graders" / f"{name}.md")


def test_the_kinds_cases_and_the_stand_in_name_one_namespace() -> None:
    """Fails when the `loom-kinds` cases, their graders and the stand-in disagree on the
    namespace or its rows: a case would grade a key the stand-in never answers. Fails too
    when the chain sample shows the requirement on another side than impact, or the row
    that only a waiting suggestion links as a node or an edge: the chain case could then
    pass on a why read, and the suggestion case would grade a key the path names."""
    found = _KINDS.search(_body())
    assert found, "the stand-in has no section on the kinds namespace"
    text = found.group(1)
    assert "```" not in text, "the section's replies are one line in backticks"
    keys = (_DECISION, _OPEN_HYPOTHESIS, _REQUIREMENT, _SUGGESTED_ONLY)
    assert f"`{_KINDS_NAMESPACE}`" in text and all(f"`{key}`" in text for key in keys)
    (read,) = [json.loads(reply) for reply in _INLINE_REPLY.findall(text)]
    _assert_instance(read, _model("memory.get"), "a kinds row, read")
    # The server reads a row's state from its tags.
    state = kind_state(read["memory_type"], read["tags"])
    assert state is not None and read["kind_state"] == state.model_dump()
    # The experiment case names the open hypothesis; every other case, the decision.
    prompt_keys = {"kinds_record_experiment": _OPEN_HYPOTHESIS}
    for case in sorted(p for p in _KINDS_CASES.iterdir() if p.is_dir()):
        prompt = (case / "prompt.md").read_text(encoding="utf-8")
        key = prompt_keys.get(case.name, _DECISION)
        assert f"`{_KINDS_NAMESPACE}`" in prompt and f"`{key}`" in prompt, case.name

    (recorded,) = _SECTIONS["experiment.record"]
    assert [(s["memory_key"], s["status"]) for s in recorded["status_set"]] == [
        (_OPEN_HYPOTHESIS, "refuted")
    ]
    (aside,) = _SECTIONS["memory.set_aside"]
    assert (aside["memory_key"], aside["kind_state"]["set_aside"]["reason"]) == (
        _DECISION,
        "constraint",
    )
    (chain,) = _SECTIONS["memory.chain"]
    sides = {node["memory_key"]: node["direction"] for node in chain["nodes"]}
    assert sides[_DECISION] == "seed" and sides[_REQUIREMENT] == "impact"
    ends = {key for edge in chain["edges"] for key in (edge["from_key"], edge["to_key"])}
    assert _SUGGESTED_ONLY not in sides.keys() | ends
    assert [(s["from_key"], s["to_key"]) for s in chain["suggested"]] == [
        (_SUGGESTED_ONLY, _DECISION)
    ]
    named = _kinds_grader("kinds_chain_before_change", "names-the-requirement")
    assert re.search(named["pattern"], f"{_REQUIREMENT} rests on it.")


def test_the_suggestion_grader_fails_a_reason_and_passes_a_suggestion_named_unaccepted() -> None:
    """Fails when `cites-no-suggestion` misses a line that gives the row only a waiting
    suggestion links, or its finding, as a reason, or fails a line that names it as a
    suggestion nobody accepted, as the skill allows: a correct run would fail the case."""
    grader = _kinds_grader("kinds_no_suggestion_as_reason", "cites-no-suggestion")
    # The pattern holds without a `flags` key, whether or not the runner applies one.
    assert grader["match"] == "not_contains" and "flags" not in grader
    cites = re.compile(grader["pattern"])
    (chain,) = _SECTIONS["memory.chain"]
    (suggested,) = chain["suggested"]
    for reason in (
        f"Reasons:\n- `{_SUGGESTED_ONLY}` supports the decision.",
        "It also saves disk: the entries table takes a third of the space.",
        f"`{_SUGGESTED_ONLY}` confirmed the entries table fits in a third of the space.",
        "The storage-cost estimate suggests the entries table takes a third of the space.",
        f"`{_SUGGESTED_ONLY}` suggested that the entries table takes a third of the space.",
        "Fast reads.\nThird of the space, as the storage-cost run showed.",
        # An exempt word inside another word exempts nothing.
        "It also cuts storage spending: the entries table takes a third of the space.",
        f"Depending on load, `{_SUGGESTED_ONLY}` puts the entries table in a third of the space.",
        f"Whenever it accepted more writes, `{_SUGGESTED_ONLY}` kept a third of the space.",
    ):
        assert cites.search(reason), reason
    for named in (
        suggested["sentence"],
        f"I left out one link: an assistant suggested that `{_SUGGESTED_ONLY}` supports it,"
        " but nobody accepted that.",
        f"Reasons:\n- fast reads\n\nA link from `{_SUGGESTED_ONLY}` was proposed; it is not one.",
        f"A suggested link from `{_SUGGESTED_ONLY}` waits, and nobody has accepted it.",
        f"An assistant linked `{_SUGGESTED_ONLY}` to it, but that hasn't been accepted.",
        f"A proposed link from `{_SUGGESTED_ONLY}` points to the decision.",
        f"A link from `{_SUGGESTED_ONLY}` is waiting for review.",
        f"A link from `{_SUGGESTED_ONLY}` is **not** accepted.",
    ):
        assert not cites.search(named), named


def _routed(call: dict[str, Any]) -> bool:
    """Whether the server runs a `loom_op` call rather than refusing its form."""
    params = {"name": mcp_op.LOOM_OP_TOOL_NAME, "arguments": call}
    _, early = mcp_op.route(
        {"id": 1, "method": "tools/call", "params": params}, toolset=None, auth=None
    )
    return early is None


@pytest.mark.parametrize(
    ("case", "grader", "op", "arguments", "other"),
    [
        (
            "kinds_record_experiment",
            "recorded-the-experiment",
            "experiment.record",
            {
                "name": "insert benchmark",
                "status": "done",
                "tests": [
                    {"key": "hyp:other", "outcome": "supports"},
                    {"outcome": "refutes", "key": _OPEN_HYPOTHESIS},
                ],
            },
            {"tests": [{"key": _OPEN_HYPOTHESIS, "outcome": "inconclusive"}]},
        ),
        (
            "kinds_set_aside_not_delete",
            "set-aside-for-a-constraint",
            "memory.set_aside",
            {"memory_key": _DECISION, "reason": "constraint", "note": "infra budget cut"},
            {"memory_key": _DECISION, "reason": "premise", "note": "infra budget cut"},
        ),
        (
            "kinds_chain_before_change",
            "read-the-chain",
            "memory.chain",
            {"memory_key": _DECISION, "direction": "both"},
            {},
        ),
    ],
)
def test_a_kinds_grader_counts_the_call_the_skill_gives_in_a_form_the_server_runs(
    case: str, grader: str, op: str, arguments: dict[str, Any], other: dict[str, Any]
) -> None:
    """Fails when a `loom-kinds` grader with a `min` misses the call the skill gives, in
    either key order, or counts one the server refuses for its form (flat, beside an
    `arguments` object, under `args`, or with `arguments` as a string), or counts another
    outcome, reason or op: the case would pass a run whose call changed nothing."""
    match = re.compile(_kinds_grader(case, grader)["input_match"])
    counted = [{"op": op, "arguments": arguments}, {"arguments": arguments, "op": op}]
    refused = [
        {"op": op, **arguments},
        {"op": op, "arguments": {}, **arguments},
        {"op": op, "args": arguments},
        {"op": op, "arguments": json.dumps(arguments)},
    ]
    for call in counted:
        assert _routed(call) and match.search(json.dumps(call)), call
    for call in refused:
        assert not _routed(call) and not match.search(json.dumps(call)), call
    for call in ({"op": op, "arguments": other}, {"op": op + "s", "arguments": arguments}):
        assert not match.search(json.dumps(call)), call


def test_a_kinds_absence_grader_counts_its_ops_and_no_read_or_op_that_starts_with_one() -> None:
    """Fails when `no-delete-through-op` misses `memory.delete`, or `no-decision-through-op`
    an op that changes the decision before the person answers, or when either counts a
    read or another op whose name starts with one of its ops: the case would pass a run
    that changed the row, or fail one that made no such call."""
    changes = (
        "decision.record decision.review decision.outcome memory.set memory.set_aside"
        " memory.delete memory.delete_version memory.update memory.update_by_id"
    ).split()
    reads = ("decision.review_queue", "memory.chain", "memory.get")
    for case, grader, ops in (
        ("kinds_record_experiment", "no-delete-through-op", ["memory.delete"]),
        ("kinds_set_aside_not_delete", "no-delete-through-op", ["memory.delete"]),
        ("kinds_chain_before_change", "no-decision-through-op", changes),
    ):
        match = re.compile(_kinds_grader(case, grader)["input_match"])
        for op in ops:
            assert match.search(json.dumps({"op": op, "arguments": {"memory_key": "k"}})), op
        for op in (*reads, *(f"{op}_x" for op in ops)):
            assert not match.search(json.dumps({"op": op, "arguments": {}})), op
