"""The coding-agent plugin's own defaults and its skills' receipt, conflict,
document-guard and problem-report text, against the server they talk to.

The plugin holds three of the server's constants on its side, to save a request
the server would refuse or store empty; its `loom-memory` skill tells an agent
how to read a `memory.set` receipt, how to write a document over the revision it
read, and how to report a fact that is not its to change; its `loom-memory` and
`loom-mentor` skills say who settles a conflict and through which call; its
prompt-recall hook keeps the server's label legend by the label words it knows;
and its README repeats the docs' paragraph on undecided memories. The server is
the reference for each: a test reads the plugin's file and the server's model,
setting, MCP routing or page.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import get_args

from server.knowledge.api.models_knowledge import (
    KnowledgeGetOutput,
    KnowledgeSearchInput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.api.models_reports import KnowledgeReportSearch
from server.knowledge.domain.write_outcome import Outcome
from server.memory.api.models_bulk import _Message
from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_crud import MemoryGetOutput, MemorySetOutput
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "integrations" / "claude-code-plugin"
SKILL = PLUGIN / "skills" / "loom-memory"
MENTOR_SKILL = PLUGIN / "skills" / "loom-mentor"
# The skill files the MCP transport serves to a client without the plugin.
SERVED_SKILLS = ROOT / "server" / "transport" / "served_skills"
# The values `MemorySetOutput.status` takes where the write path sets it.
RECEIPT_STATUSES = {"active", "duplicate", "proposed"}
# A merge answers these too and writes nothing at the requested key, so a
# receipt passage that names one reads a merge as a saved row.
MERGE_ALSO_ANSWERS = {"memory_id", "version"}
# `name` or `name: value`, as the skill writes a field of the receipt.
_FIELD = re.compile(r"([a-z_]+)(?:: (\w+))?")
# The op an agent files a problem report with, and the heading of the passage that says
# when and how: the same in every copy of the skill and on the agent instructions page.
REPORT_OP = "knowledge.reports.submit"
REPORT_TITLE = "Reporting a problem with knowledge that is not yours to change"
# The heading of the reference passage on writing a document over the revision read,
# and the pointer to it that ends the `SKILL.md` bullet on that write.
GUARD_TITLE = "Changing a document someone else may change"
GUARD_POINTER = f'"{GUARD_TITLE}" in `reference.md`'
# What that write sends from its read: an upsert replaces the title, description, tags
# and metadata.
GUARD_FIELDS = {"expected_revision", "title", "description", "tags", "metadata"}
# The heading of the reference passage on the document search filters `loom_search` lacks.
SEARCH_FILTERS_TITLE = "Finding documents by date, folder, format, block type or every tag"
INSTRUCTIONS_PAGE = ROOT / "docs" / "features" / "integrations" / "agent-instructions.md"
# The copies of the memory skill's reference: the Codex plugin's, the one a client
# installs without a plugin, and the one the MCP transport serves.
REFERENCE_COPIES = {
    "the Codex plugin": ROOT / "integrations/codex-plugin/skills/loom-memory/reference.md",
    "the standalone skill": ROOT / "skills" / "loom-memory" / "reference.md",
    "the served skill": SERVED_SKILLS / "loom-memory" / "reference.md",
}
# The answer field a report's argument is copied from, and the model that serves it.
_READ_FIELDS = {
    "version_text": MemoryGetOutput,
    "content_sha256": MemoryGetOutput,
    "doc_id": KnowledgeGetOutput,
    "revision": KnowledgeGetOutput,
}
# The fields of a search's result that a report of missing knowledge sends in `search`.
_SEARCH_VERDICT = ("request_id", "op", "abstain_code", "term_leg", "retrieval_risk")
# In backticks: a word, a dotted op name, and a `field: "value"` pair.
_WORD = re.compile(r"[a-z_]+")
_OP_NAME = re.compile(r"[a-z_]+(?:\.[a-z_]+)+")
_FIELD_VALUE = re.compile(r'([a-z_]+): "([^"]*)"')
# Where the paragraph on why a memory no longer appears at session start opens and
# closes: the same text on the extraction page and in the plugin README.
WHY_UNDECIDED_START = "A memory a coding session stored"
WHY_UNDECIDED_END = "`memory.list undecided_only` lists them."


def test_the_plugin_skip_list_is_the_servers_default() -> None:
    """Fails when the tools the capture hook does not observe differ from the
    server's `observe_skip_tools` default: a tool only the server skips costs a
    request whose observation is stored with no content."""
    source = (PLUGIN / "lib" / "after-tool.mjs").read_text(encoding="utf-8")
    constant = re.search(r"const DEFAULT_SKIP_TOOLS =(.*?);", source, re.DOTALL)
    assert constant, "lib/after-tool.mjs no longer defines DEFAULT_SKIP_TOOLS"
    plugin = "".join(re.findall(r'"([^"]*)"', constant.group(1))).split(",")

    assert plugin == Settings.model_fields["observe_skip_tools"].default.split(",")


def test_the_plugin_budget_bounds_are_the_ops() -> None:
    """Fails when the session-start hook clamps `LOOM_CONTEXT_TOKEN_BUDGET` to
    another range than `context.pack` takes for `token_budget`: the op refuses
    a value outside its range, and the session starts with no primer."""
    source = (PLUGIN / "hooks" / "loom-session-start.mjs").read_text(encoding="utf-8")
    clamp = re.search(r'envNumber\(\s*"LOOM_CONTEXT_TOKEN_BUDGET",\s*(\d+),\s*\{([^}]*)\}', source)
    assert clamp, "the session-start hook no longer clamps LOOM_CONTEXT_TOKEN_BUDGET"
    fallback = int(clamp.group(1))
    bounds = {name: int(value) for name, value in re.findall(r"(\w+):\s*(\d+)", clamp.group(2))}

    limits = ContextPackInput.model_fields["token_budget"].metadata
    ge = next(m.ge for m in limits if hasattr(m, "ge"))
    le = next(m.le for m in limits if hasattr(m, "le"))
    assert bounds == {"min": ge, "max": le}
    # An unset variable is sent as the fallback, which nothing clamps.
    assert ge <= fallback <= le


def test_the_plugin_msg_id_bound_is_the_servers() -> None:
    """Fails when the capture body keeps a longer `msg_id` than `memory.set_from_messages`
    takes on a message: the server refuses the whole capture, and every later window of the
    session carries the same id."""
    source = (PLUGIN / "lib" / "session-memory.mjs").read_text(encoding="utf-8")
    constant = re.search(r"const MSG_ID_MAX = (\d+);", source)
    assert constant, "lib/session-memory.mjs no longer defines MSG_ID_MAX"
    limits = _Message.model_fields["msg_id"].metadata
    assert int(constant.group(1)) == next(m.max_length for m in limits if hasattr(m, "max_length"))


def _receipt_passages() -> dict[str, str]:
    """The passages of the memory skill that say how to read a `memory.set` receipt."""
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    reference = (SKILL / "reference.md").read_text(encoding="utf-8")
    found = {
        "SKILL.md, the receipt bullet": re.search(
            r"^- Read the receipt:.*?(?=^- )", skill, re.DOTALL | re.MULTILINE
        ),
        "reference.md, the receipt bullets": re.search(
            r"^## Reading what Loom hands back\n(.*?)(?=^- \*\*A moved key)",
            reference,
            re.DOTALL | re.MULTILINE,
        ),
        'reference.md, the "Saved" line': re.search(r'^- "Saved" → .*$', reference, re.MULTILINE),
    }
    missing = [name for name, match in found.items() if match is None]
    assert not missing, f"the memory skill no longer has: {missing}"
    return {name: match.group(0) for name, match in found.items() if match}


def test_the_memory_skill_names_only_receipt_fields_and_statuses() -> None:
    """Fails when the skill's receipt text names a field `MemorySetOutput` does
    not have, or a `status` no receipt carries (`conflicted` is a row's later
    state, never a receipt's): an agent then reads a write as saved, or waits
    for a status that never comes. Fails too when a passage does not name
    `noop`, or names `memory_id` or `version`: a merge answers both and writes
    nothing at the requested key, and a passage can name `noop` for the merge
    and still read saved from those two."""
    for where, text in _receipt_passages().items():
        named = [m for token in re.findall(r"`([^`]+)`", text) if (m := _FIELD.fullmatch(token))]
        assert named, f"{where} names no field of the receipt"
        names = {m.group(1) for m in named}
        assert "noop" in names, f"{where} does not read saved from noop"
        assert not names & MERGE_ALSO_ANSWERS, (
            f"{where} reads saved from a field a merge also answers: "
            f"{sorted(names & MERGE_ALSO_ANSWERS)}"
        )
        for field in named:
            name, value = field.groups()
            assert name in MemorySetOutput.model_fields, f"{where}: `{field.group(0)}`"
            if name == "status" and value:
                assert value in RECEIPT_STATUSES, f"{where}: `{field.group(0)}`"


def test_the_memory_skill_reads_a_review_required_receipt() -> None:
    """Fails when the memory skill has no bullet of its own for a write the review rule
    stored as a proposal, or names another advisory code than the one the server puts
    in `advisories`: an agent then reads the write as saved, or writes it again under
    another key. Fails too when the bullet names another op than the one the server's
    refusal over an accepted fact names, an op `loom_op` does not reach, or when a copy
    of the skill lacks the bullet."""
    from server.memory.domain import review_policy
    from server.transport import mcp_op

    code = review_policy.SET_ADVISORY.split(":", 1)[0]
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    found = re.search(r"^- `status: proposed`.*?(?=^- )", skill, re.DOTALL | re.MULTILINE)
    assert found, "the memory skill has no bullet for a `status: proposed` receipt"
    bullet = " ".join(found.group(0).split())
    tokens = re.findall(r"`([^`]+)`", bullet)
    assert "advisories" in tokens and "advisories" in MemorySetOutput.model_fields
    # Every bare word in backticks is a receipt field, the tool, or the advisory's code.
    words = {t for t in tokens if _WORD.fullmatch(t)}
    codes = words - set(MemorySetOutput.model_fields) - {mcp_op.LOOM_OP_TOOL_NAME}
    assert codes == {code}, f"the skill reads {sorted(codes)}; the server sends `{code}`"
    ops = {t for t in tokens if _OP_NAME.fullmatch(t)}
    assert len(ops) == 1, f"the bullet names one op, not {sorted(ops)}"
    (op,) = ops
    assert f"`{op}`" in review_policy.SET_OVER_FACT, f"the server's refusal does not name {op}"
    assert mcp_op.reachable(OPERATIONS_BY_NAME[op], "coding"), f"loom_op does not route {op}"
    copies = {
        "the Codex plugin": ROOT / "integrations/codex-plugin/skills/loom-memory/SKILL.md",
        "the standalone skill": ROOT / "skills" / "loom-memory" / "SKILL.md",
        "the served skill": SERVED_SKILLS / "loom-memory" / "SKILL.md",
    }
    for where, path in copies.items():
        assert bullet in " ".join(path.read_text(encoding="utf-8").split()), where


def _conflict_clause(reference: str) -> str:
    """The clause of a `loom-memory` reference that says who settles a conflict
    between two rows, to the parenthesis that closes it."""
    clause = re.search(r"a conflict between two rows is.*?\)(?=, or say in)", reference, re.DOTALL)
    assert clause, "the memory skill no longer says who settles a conflict between two rows"
    return clause.group(0)


def test_the_conflict_passage_names_both_server_behaviours() -> None:
    """Fails when the memory skill's conflict clause or the mentor skill's row
    for facts that disagree does not name `conflicts.resolve`, the Review queue
    and the code a server answers for an operation it keeps off MCP: a plugin
    may talk to a server that serves the operation or to one that refuses it,
    and an agent told only one of the two leaves a conflict it could settle or
    stops at the refusal. Fails too when either file says the operations are
    off MCP, or when the server hides one of them again and the text does not
    follow."""
    from server.transport import mcp_op

    refused = mcp_op.hidden_refusal("conflicts.allowlist_remove", None)
    assert refused, "conflicts.allowlist_remove is no longer kept off MCP"
    served = ("conflicts.list", "conflicts.resolve")
    assert not [name for name in served if mcp_op.is_hidden(name)]

    memory = (SKILL / "reference.md").read_text(encoding="utf-8")
    mentor = (MENTOR_SKILL / "reference.md").read_text(encoding="utf-8")
    row = re.search(r"^\| the namespace holds facts that disagree \|.*$", mentor, re.MULTILINE)
    assert row, "the mentor skill no longer has the row for facts that disagree"
    passages = {"loom-memory": _conflict_clause(memory), "loom-mentor": row.group(0)}
    for where, text in passages.items():
        for needed in ("`conflicts.resolve`", "Review queue", f"`{refused['code']}`"):
            assert needed in " ".join(text.split()), f"{where}: the passage lacks {needed}"
    assert "`conflicts.list`" in row.group(0)
    for where, text in {"loom-memory": memory, "loom-mentor": mentor}.items():
        for stale in ("is not on MCP", "over HTTP/SDK"):
            assert stale not in text, f"{where}/reference.md still says {stale!r}"
    # The mentor skill's example of an op kept off MCP is one this server keeps off.
    example = re.search(r"An op hidden from MCP \(`([^`]+)`\)", mentor)
    assert example, "the mentor skill no longer names an op hidden from MCP"
    assert mcp_op.is_hidden(example.group(1)), f"{example.group(1)} is not hidden from MCP"


def test_the_served_memory_skill_carries_the_plugins_conflict_clause() -> None:
    """Fails when the `loom-memory` reference the MCP transport serves does not
    hold the plugin's conflict clause, white space aside: a client without the
    plugin is then told nothing, or something else, about settling a conflict."""
    served = (SERVED_SKILLS / "loom-memory" / "reference.md").read_text(encoding="utf-8")
    clause = _conflict_clause((SKILL / "reference.md").read_text(encoding="utf-8"))

    assert " ".join(clause.split()) in " ".join(served.split())


def _section(path: Path, title: str) -> str:
    """The section of a Markdown file under the `## ` heading `title`."""
    text = path.read_text(encoding="utf-8")
    found = re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", text, re.DOTALL | re.MULTILINE)
    assert found, f"{path.name} has no section {title!r}"
    return found.group(1)


def test_the_report_section_names_fields_the_ops_have() -> None:
    """Fails when the passage on filing a problem report, in the memory skill or on
    the agent instructions page, names an op the registry lacks or MCP hides, an
    argument `knowledge.reports.submit` does not take, a `kind` or `target_kind`
    outside its literal, or an answer field the op it is read from does not serve:
    an agent that follows it sends a call the server refuses. Fails too when the op
    is hidden from MCP, is not routed on the plugins' connection or is routed on a
    read-only one: the passage then names a call the session cannot make, or
    misstates who is refused."""
    from server.transport import mcp_op

    op = OPERATIONS_BY_NAME[REPORT_OP]
    sent = op.input_model.model_fields
    answered = op.output_model.model_fields
    values = {
        name: {str(v) for v in get_args(sent[name].annotation)} for name in ("kind", "target_kind")
    }
    known = (
        set(sent)
        | set(answered)
        | {name for model in _READ_FIELDS.values() for name in model.model_fields}
        | values["kind"]
        | {role.name.lower() for role in Role}
        | set(mcp_op.TOOLS_BY_NAME)
        | {mcp_op.LOOM_OP_TOOL_NAME}
        # The fields of the search a report with no target names.
        | set(KnowledgeReportSearch.model_fields)
    )
    for path in (SKILL / "reference.md", INSTRUCTIONS_PAGE):
        where, text = path.name, _section(path, REPORT_TITLE)
        tokens = re.findall(r"`([^`\n]+)`", text)
        for token in tokens:
            if _OP_NAME.fullmatch(token):
                assert token in OPERATIONS_BY_NAME, f"{where}: no op `{token}`"
                assert not mcp_op.is_hidden(token), f"{where}: `{token}` is not on MCP"
            elif pair := _FIELD_VALUE.fullmatch(token):
                name, value = pair.groups()
                assert name in sent, f"{where}: `{name}` is no argument of {REPORT_OP}"
                assert value in values.get(name, {value}), f"{where}: `{token}`"
            elif _WORD.fullmatch(token):
                assert token in known, f"{where}: `{token}` is no field, kind, role or tool"
                if token.startswith("target_"):
                    assert token in sent, f"{where}: `{token}` is no argument of {REPORT_OP}"
        needed = {
            REPORT_OP,
            "kind",
            *values["kind"],
            "target_key",
            "target_version",
            "target_sha256",
            "target_doc_id",
            "problem",
            "suggested_correction",
            *_READ_FIELDS,
            "report_id",
            # What a report of missing knowledge takes from the search's result.
            "search",
            *_SEARCH_VERDICT,
        }
        assert not needed - set(tokens), f"{where} does not name {sorted(needed - set(tokens))}"
        assert set(_SEARCH_VERDICT) <= set(KnowledgeReportSearch.model_fields)
        assert "search.query" in get_args(KnowledgeReportSearch.model_fields["op"].annotation)
        for name, model in _READ_FIELDS.items():
            assert name in model.model_fields, f"{where}: {model.__name__} has no `{name}`"
        assert "report_id" in answered, f"{where}: {REPORT_OP} answers no `report_id`"
        # A worked call is one the op's input model takes.
        for sample in re.findall(r"^```json\n(.*?)\n```$", text, re.DOTALL | re.MULTILINE):
            call = json.loads(sample)
            assert call["op"] == REPORT_OP, f"{where}: the example calls {call['op']}"
            assert set(call["arguments"]) <= set(sent), f"{where}: the example's arguments"
            op.input_model.model_validate({"org": "acme", **call["arguments"]})

    assert not mcp_op.is_hidden(REPORT_OP)
    assert mcp_op.reachable(op, "coding"), "the plugins' connection does not route a report"
    assert not mcp_op.reachable(op, "readonly"), "a read-only connection routes a report"


def test_the_report_section_has_one_title_in_every_copy() -> None:
    """Fails when a copy of the memory skill's reference, or the agent instructions
    page, lacks the heading of the passage on filing a problem report, and when
    `SKILL.md` does not name it: the bullet that sends an agent to the passage then
    names a section its copy does not have."""
    heading = f"## {REPORT_TITLE}"
    files = {
        "the plugin": SKILL / "reference.md",
        **REFERENCE_COPIES,
        "the agent instructions page": INSTRUCTIONS_PAGE,
    }
    missing = [
        where
        for where, path in files.items()
        if heading not in path.read_text(encoding="utf-8").splitlines()
    ]
    assert not missing, f"no heading {heading!r} in: {missing}"
    skill = " ".join((SKILL / "SKILL.md").read_text(encoding="utf-8").split())
    assert f'"{REPORT_TITLE}" in `reference.md`' in skill


def test_the_report_bullet_names_what_the_op_takes() -> None:
    """Fails when the memory skill's bullet on a fact that is not yours to change does
    not name the report op and the fields that point it at a memory, or names an
    argument `knowledge.reports.submit` does not take, a `kind` or `target_kind`
    outside its literal, or a read field `memory.get` does not answer. Agents act on
    this bullet without opening the reference, so what it names is the call they send."""
    from server.transport import mcp_op

    sent = OPERATIONS_BY_NAME[REPORT_OP].input_model.model_fields
    values = {
        name: {str(v) for v in get_args(sent[name].annotation)} for name in ("kind", "target_kind")
    }
    known = set(sent) | values["kind"] | {mcp_op.LOOM_OP_TOOL_NAME, "version_text"}
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    found = re.search(
        r"^- A fact or passage that is wrong.*?(?=^- )", skill, re.DOTALL | re.MULTILINE
    )
    assert found, "the memory skill has no bullet on a fact that is not yours to change"
    tokens = re.findall(r"`([^`]+)`", found.group(0))
    for token in tokens:
        if pair := _FIELD_VALUE.fullmatch(token):
            name, value = pair.groups()
            assert value in values.get(name, set()), f"`{token}` is no value {REPORT_OP} takes"
        elif _WORD.fullmatch(token):
            assert token in known, f"`{token}` is no argument or kind of {REPORT_OP}"
    needed = {REPORT_OP, "memory.get", 'target_kind: "memory"', "target_key", "target_version"}
    assert not needed - set(tokens), f"the bullet does not name {sorted(needed - set(tokens))}"
    assert "version_text" in tokens and "version_text" in MemoryGetOutput.model_fields


def test_the_document_search_section_names_what_the_op_takes() -> None:
    """Fails when a copy of the memory skill's reference lacks the passage on finding
    documents by date, folder, format, block type or every tag, names there an argument
    `knowledge.search` does not take, or says `loom_search` takes a filter it lacks; and
    when MCP hides the op: an agent that follows the passage then sends a filter the
    server drops, or a call it refuses."""
    from server.memory.api.models_loom_search import SearchInput
    from server.transport import mcp_op

    op = "knowledge.search"
    sent = set(KnowledgeSearchInput.model_fields)
    filters = {"since", "until", "uri_prefix", "formats", "block_types", "tags", "tags_every"}
    for where, path in {"the plugin": SKILL / "reference.md", **REFERENCE_COPIES}.items():
        tokens = re.findall(r"`([^`\n]+)`", _section(path, SEARCH_FILTERS_TITLE))
        calls = {op, mcp_op.LOOM_OP_TOOL_NAME, "loom_search"}
        assert calls <= set(tokens), f"{where} does not name {sorted(calls - set(tokens))}"
        named = {token.removesuffix(": true") for token in tokens if token not in calls}
        assert named <= sent, f"{where}: no argument of {op}: {sorted(named - sent)}"
        assert named == filters, f"{where} does not name {sorted(filters - named)}"
        assert "tags_every: true" in tokens, where
        # The passage says `loom_search` takes `since`, `until` and `tags` of these.
        assert named & set(SearchInput.model_fields) == {"since", "until", "tags"}, where
    assert not mcp_op.is_hidden(op)
    assert mcp_op.reachable(OPERATIONS_BY_NAME[op], "coding")


def _guard_passages() -> dict[str, str]:
    """Each copy's passages on writing a document over the revision read: the
    `SKILL.md` bullet, on one line and without its pointer to the reference section,
    and that section. Fails when a bullet does not point to the section."""
    copies = {"the plugin": SKILL, **{w: p.parent for w, p in REFERENCE_COPIES.items()}}
    found: dict[str, str] = {}
    for where, folder in copies.items():
        skill = (folder / "SKILL.md").read_text(encoding="utf-8")
        bullet = re.search(r"^- To change a document,.*?(?=^- )", skill, re.DOTALL | re.MULTILINE)
        assert bullet, f"{where}: SKILL.md has no bullet on changing a document"
        text = " ".join(bullet.group(0).split())
        assert GUARD_POINTER in text, f"{where}: SKILL.md does not point to {GUARD_TITLE!r}"
        found[f"{where}, SKILL.md"] = text.replace(GUARD_POINTER, "")
        found[f"{where}, reference.md"] = _section(folder / "reference.md", GUARD_TITLE)
    return found


def test_memory_skill_names_the_document_guard() -> None:
    """Fails when a copy of the memory skill does not tell an agent to send
    `expected_revision` with the title, description, tags and metadata it read, or
    names a field the document write and read ops do not have, an op the registry
    lacks, or an `outcome` value no write answers: an agent that follows it sends a
    guard the server ignores or waits for an answer that never comes, and overwrites
    what someone wrote since its read, or clears the title, description, tags and
    metadata."""
    fields = (
        set(KnowledgeUpsertInput.model_fields)
        | set(KnowledgeUpsertOutput.model_fields)
        | set(KnowledgeGetOutput.model_fields)
    )
    outcomes = set(get_args(Outcome))
    for where, text in _guard_passages().items():
        tokens = re.findall(r"`([^`]+)`", text)
        missing = GUARD_FIELDS.difference(tokens)
        assert not missing, f"{where} does not name {sorted(missing)}"
        for token in tokens:
            if value := re.fullmatch(r"outcome: (\w+)", token):
                assert value.group(1) in outcomes, f"{where}: `{token}`"
            elif _OP_NAME.fullmatch(token):
                assert token in OPERATIONS_BY_NAME, f"{where}: `{token}`"
            elif _WORD.fullmatch(token):
                assert token in fields | outcomes, f"{where}: `{token}`"


def test_the_team_rule_sentence_agrees_with_the_member_rule() -> None:
    """Fails when "Team file rules" has no sentence on a report, or when the sentence
    says a refused member cannot file one while the server takes it: the op joined
    the writes a repository member makes without `writer`, or its role dropped below
    `writer`. A member whose write to another's rule was refused holds no `writer`
    on that namespace, so offering a report there sends the agent into a second
    refusal."""
    from server.code.app.member_writes import CODE_MEMBER_WRITE_OPS

    rules = " ".join(_section(SKILL / "reference.md", "Team file rules").split())
    sentences = [s for s in re.split(r"(?<=\.) ", rules) if "report" in s]
    assert len(sentences) == 1, f"Team file rules: one sentence on a report, not {sentences}"
    assert "not open to you" in sentences[0] and "`writer`" in sentences[0]
    assert REPORT_OP not in CODE_MEMBER_WRITE_OPS
    assert OPERATIONS_BY_NAME[REPORT_OP].required_role >= Role.WRITER


def _why_undecided(path: Path) -> str:
    """The paragraph on why a memory no longer appears at session start, in `path`, on
    one line."""
    text = " ".join(path.read_text(encoding="utf-8").split())
    start = text.find(WHY_UNDECIDED_START)
    end = text.find(WHY_UNDECIDED_END, start)
    assert start >= 0 and end >= 0, f"{path.relative_to(ROOT)}: no paragraph on undecided memories"
    return text[start : end + len(WHY_UNDECIDED_END)]


def test_why_undecided_paragraph_is_one_text() -> None:
    """Fails when the paragraph that tells people why a memory no longer appears at
    session start reads differently on the extraction page and in the plugin README: a
    way to decide a memory added to one copy only."""
    page = _why_undecided(ROOT / "docs" / "features" / "memory" / "extraction.md")

    assert _why_undecided(PLUGIN / "README.md") == page


def test_session_answer_only_where_a_capture_runs() -> None:
    """Fails when a skill copy for a client with no capture (installed without a plugin,
    or served over MCP) tells the agent a user's answer in the session decides an idea,
    or a plugin copy leaves the answer out: only a capture adopts it."""
    captured = ("claude-code-plugin", "codex-plugin")
    for skill in ("loom-memory", "loom-status"):
        for plugin in captured:
            text = " ".join((ROOT / "integrations" / plugin / "skills" / skill / "SKILL.md")
                            .read_text(encoding="utf-8").split())  # fmt: skip
            assert "The user decides it by saying so" in text, f"{plugin} {skill}"
            assert "capture adopts, or by pinning it." in text, f"{plugin} {skill}"
    for path in (
        ROOT / "skills" / "loom-memory" / "SKILL.md",
        ROOT / "skills" / "loom-status" / "SKILL.md",
        SERVED_SKILLS / "loom-memory" / "SKILL.md",
    ):
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert "The user decides it by pinning it." in text, path
        assert "capture adopts" not in text, path


def test_every_legend_part_names_a_label_prompt_recall_keeps_it_for() -> None:
    """Fails when a sentence of the label legend the server prints names no label word
    that the prompt-recall hook knows (`EXPLAINED_WORDS`): the hook keeps a part with no
    such word whatever lines it kept, so the recall would explain a label it does not
    show."""
    from server.memory.domain import served_label

    source = (PLUGIN / "lib" / "prompt-recall.mjs").read_text(encoding="utf-8")
    words = re.search(r"const EXPLAINED_WORDS =\s+/(.+)/g;", source)
    assert words, "lib/prompt-recall.mjs no longer defines EXPLAINED_WORDS"
    sentences = [part.sentence for part in served_label.LEGEND_PARTS]

    assert [s for s in sentences if not re.search(words.group(1), s)] == []
