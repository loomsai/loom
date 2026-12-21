"""The coding-agent plugin's own defaults and its skills' receipt, conflict,
document-guard and problem-report text, against the server they talk to.

The plugin holds four of the server's constants on its side: three save a request
the server would refuse or store empty, and the hint hook's cap is the default of
the server's; its `loom-memory` skill tells an agent
how to read a `memory.set` receipt, how to write a document over the revision it
read, and how to report a fact that is not its to change; its `loom-memory` and
`loom-mentor` skills say who settles a conflict and through which call; its
`loom-mentor` skill names the arguments of `decision.record` and, with the hook
reference, where the server counts a session's hints and who shows a code once; its
prompt-recall hook keeps the server's label legend by the label words it knows;
its README repeats the docs' paragraph on undecided memories; and each text that
promises the namespace health block or the Stop hook's line says which sessions
get them. The server is the reference for each: a test reads the plugin's file
and the server's model, setting, MCP routing, read scope list or page.

The plugin also holds two rules for values it reads from the machine before any
request: which token a header carries, and how a repository address is read. Each
has one table under tests/fixtures/ that the plugin's own tests read; here the
`loom` commands and the Python SDK are held to the token table (the address table
is held in tests/unit/test_checkout.py). The address table also holds the bounds the
plugins keep a reference and a checkout's lookup to, which are the server's.

A third table holds the text a hook hands its host: the characters a hook writes as
escapes are the ones the MCP transport writes as escapes in a tool result.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import get_args

import pytest
from loom.credentials import _header_text
from pydantic import TypeAdapter, ValidationError

from server.cli._client import _NOT_HEADER_TEXT, token_refusal
from server.code.api.models_repos import CodeReposInput
from server.code.domain.index.remote import REFERENCE_CHARS_MAX, RepoReference
from server.core.invisible_chars import json_literal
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
from server.memory.api.models_decision import DecisionRecordInput
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import Settings
from tests.unit._docs_tables import cells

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
# The rows a client carries or refuses as a header value, the rows a repository
# address is read by and the rows a hook's text is written by: the plugin's tests
# read the three files.
FIXTURES = ROOT / "tests" / "fixtures"
TOKEN_ROWS = FIXTURES / "header_token_rows.json"
REFERENCE_ROWS = FIXTURES / "repo_reference_rows.json"
HOOK_TEXT_ROWS = FIXTURES / "hook_text_rows.json"
# The controls a hook's text keeps: the tab, the line feed, and the carriage return
# where a line feed follows it.
_KEPT_CONTROLS = "\t\n\r"
# The mentor skill's row for a decision, and what its brackets may hold beside the
# arguments of `decision.record` and their separators.
DECISION_ROW = "| make a decision that a future session should be able to check |"
DECISION_WORDS = "for the options not chosen"
# The page with the row of the setting that caps a session's hints, the row's words for
# where the server counts them, and the default cap with the words a text gives it in:
# the cap is a setting, so the number is its default.
CONFIGURATION = ROOT / "docs" / "reference" / "configuration.md"
HINT_COUNT_WORDS = "in each namespace the session calls"
HINT_CAP, HINT_CAP_WORDS = 6, "six by default"
# What a sentence of the mentor skill says of a code it promises once in a session, and
# what it says it of: the hook keeps one list for a session, the server one for each
# namespace and user of it.
HINT_ONCE_WORDS, HINT_ONCE_BY = "again this session", "hook"
# Where the paragraph on why a memory no longer appears at session start opens and
# closes: the same text on the extraction page and in the plugin README.
WHY_UNDECIDED_START = "A memory a coding session stored"
WHY_UNDECIDED_END = "`memory.list undecided_only` lists them."
# The guide page that says which packs carry the health block, and its words for the
# requests that get none.
HEALTH_GUIDE = ROOT / "docs" / "guides" / "optimize-namespace.md"
HEALTH_CONDITION = "narrowed to one user or session"
# How a text names the pack's health block.
HEALTH_BLOCK = "`namespace_health`"
# The folders whose Markdown an agent or a plugin user reads.
HEALTH_ROOTS = (
    "integrations/claude-code-plugin",
    "integrations/codex-plugin",
    "skills",
    "server/transport/served_skills",
)
# The words of each paragraph that names the health block or says that the Stop hook's
# line arrives, and the files that hold them: the texts of the plugins and the skills,
# and the hook's row on the plugin's page.
HEALTH_TEXTS = {
    HEALTH_BLOCK: (
        "integrations/claude-code-plugin/skills/loom-memory/reference.md",
        "integrations/claude-code-plugin/skills/loom-optimize/SKILL.md",
        "integrations/codex-plugin/skills/loom-memory/reference.md",
        "integrations/codex-plugin/skills/loom-optimize/SKILL.md",
        "skills/loom-memory/reference.md",
        "server/transport/served_skills/loom-memory/reference.md",
        "integrations/claude-code-plugin/README.md",
    ),
    "(`loom-namespace-health`) audits": (
        "integrations/claude-code-plugin/skills/loom-memory/reference.md",
        "integrations/codex-plugin/skills/loom-memory/reference.md",
    ),
    "**loom-namespace-health.**": ("integrations/claude-code-plugin/hooks/HOOKS.md",),
    "`loom-namespace-health.mjs`": ("docs/features/integrations/claude-code.md",),
}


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


def _plugin_constant(module: str, name: str) -> int:
    """The number the plugin's `lib/<module>` defines as `name`, exported or not."""
    source = (PLUGIN / "lib" / module).read_text(encoding="utf-8")
    constant = re.search(rf"const {name} = (\d+);", source)
    assert constant, f"lib/{module} no longer defines {name}"
    return int(constant.group(1))


def test_the_server_takes_a_reference_and_a_lookup_at_the_bounds_the_plugins_hold() -> None:
    """Fails when the plugins hold a repository reference, the candidates of a checkout
    or one candidate to another bound than the server takes: the server refuses a longer
    reference or a lookup of more or longer entries whole, so the checkout gets no index,
    and a lower bound leaves out a repository the server would have found."""
    bounds = json.loads(REFERENCE_ROWS.read_text(encoding="utf-8"))["bounds"]
    assert bounds == {
        "reference_chars": _plugin_constant("code-shunt.mjs", "REFERENCE_CHARS_MAX"),
        "lookup_entries": _plugin_constant("repo-scope.mjs", "LOOKUP_ENTRIES_MAX"),
        "lookup_entry_chars": _plugin_constant("repo-scope.mjs", "LOOKUP_ENTRY_CHARS_MAX"),
    }
    assert bounds["reference_chars"] == REFERENCE_CHARS_MAX
    listed = CodeReposInput.model_fields["repos"].metadata
    entries_max = next(m.max_length for m in listed if hasattr(m, "max_length"))
    assert bounds["lookup_entries"] == entries_max

    def named(chars: int) -> str:
        # Letters and `/` alone: a form the wire type refuses for nothing but its length.
        return "acme/" + "n" * (chars - len("acme/"))

    reference = TypeAdapter(RepoReference)
    longest = named(bounds["reference_chars"])
    assert reference.validate_python(longest) == longest
    with pytest.raises(ValidationError):
        reference.validate_python(longest + "n")

    entries = [f"acme/api{chr(ord('a') + i)}" for i in range(bounds["lookup_entries"] + 1)]
    assert CodeReposInput(repos=entries[:-1]).repos == entries[:-1]
    with pytest.raises(ValidationError):
        CodeReposInput(repos=entries)

    entry = named(bounds["lookup_entry_chars"])
    assert CodeReposInput(repos=[entry]).repos == [entry]
    with pytest.raises(ValidationError):
        CodeReposInput(repos=[entry + "n"])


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
        section = _section(path, SEARCH_FILTERS_TITLE)
        tokens = re.findall(r"`([^`\n]+)`", section)
        calls = {op, mcp_op.LOOM_OP_TOOL_NAME, "loom_search"}
        assert calls <= set(tokens), f"{where} does not name {sorted(calls - set(tokens))}"
        named = {token.removesuffix(": true") for token in tokens if token not in calls}
        assert named <= sent, f"{where}: no argument of {op}: {sorted(named - sent)}"
        assert named == filters, f"{where} does not name {sorted(filters - named)}"
        assert "tags_every: true" in tokens, where
        said = re.split(r"`loom_search`\s+takes", section, maxsplit=1)
        assert len(said) == 2, f"{where} does not say which of these `loom_search` takes"
        taken = set(re.findall(r"`([^`\n]+)`", said[1]))
        assert taken == named & set(SearchInput.model_fields), where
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


def _paragraphs(path: Path) -> list[str]:
    """The paragraphs of a Markdown file, each on one line: a blank line, a list item
    and a table row each start one."""
    text = path.read_text(encoding="utf-8")
    return [" ".join(part.split()) for part in re.split(r"\n\s*\n|\n(?=- |\| )", text)]


def test_every_text_that_promises_the_health_block_says_which_sessions_get_it() -> None:
    """Fails when a paragraph of the plugins, the skills or the plugin's page that names
    the pack's `namespace_health` block, or says that the Stop hook's line arrives, does
    not say that a request narrowed to one user or session gets none, in the guide
    page's words: an agent in such a session waits for a cue that never comes, and a
    reader of the page expects a line. Fails too when a text of the plugins or the skills
    names the block outside the block's row of the table, and when the read scope list
    serves `namespace.audit` to a narrowed token, which the texts say it refuses."""
    from server.identity.domain.read_scope import honours_read_scope

    guide = [p for p in _paragraphs(HEALTH_GUIDE) if HEALTH_BLOCK in p]
    assert guide and all(HEALTH_CONDITION in p for p in guide), HEALTH_GUIDE.name
    assert not honours_read_scope("namespace.audit")

    unsaid = []
    for phrase, files in HEALTH_TEXTS.items():
        for name in files:
            promises = [p for p in _paragraphs(ROOT / name) if phrase in p]
            if not promises or not all(HEALTH_CONDITION in p for p in promises):
                unsaid.append((name, phrase))
    assert unsaid == []

    tabled = set(HEALTH_TEXTS[HEALTH_BLOCK])
    named = {
        path.relative_to(ROOT).as_posix()
        for root in HEALTH_ROOTS
        for path in (ROOT / root).rglob("*.md")
        if HEALTH_BLOCK in path.read_text(encoding="utf-8")
    }
    assert named - tabled == set()


def test_the_decision_row_names_what_the_op_takes() -> None:
    """Fails when the brackets after `decision.record` in the mentor skill's row for a
    decision name an argument the op does not take, leave out one it requires beside
    the identity fields, or hold a word outside backticks other than the row's own
    "for the options not chosen": the op refuses a call built from such a row."""
    mentor = (MENTOR_SKILL / "reference.md").read_text(encoding="utf-8")
    row = next((line for line in mentor.splitlines() if line.startswith(DECISION_ROW)), "")
    assert row, "the mentor skill no longer has the row for a decision"
    brackets = re.search(r"`decision\.record` \(([^)]*)\)", row)
    assert brackets, "the row no longer lists the arguments of `decision.record`"
    named = re.findall(r"`([^`]+)`", brackets.group(1))

    fields = DecisionRecordInput.model_fields
    unknown = [name for name in named if name not in fields]
    assert not unknown, f"`decision.record` takes no {unknown}"
    required = {name for name, field in fields.items() if field.is_required()}
    missing = sorted(required - {"org", "namespace", "agent"} - set(named))
    assert not missing, f"the row does not name {missing}"
    rest = re.sub(r"`[^`]+`", "", brackets.group(1)).replace(DECISION_WORDS, "")
    assert rest.strip(" ,;") == "", f"the brackets hold more than the arguments: {rest!r}"


def test_the_hint_limit_texts_say_where_the_server_counts() -> None:
    """Fails when the hint hook's own cap is not the default of the server's
    `mentor_max_hints_per_session`, or when the mentor skill's row for a tool result or
    the hook reference's `loom-mentor-hint` entry gives that cap without the words the
    setting's row has for where the server counts it, or as a number that is not said
    to be the default: the server counts in each namespace a session calls, up to a
    setting, so a session of two namespaces is sent more hints than a cap "per session"
    promises. Fails too when a sentence of the mentor skill promises a code once in a
    session of anything but the hook, which alone keeps one list for the session."""
    assert Settings.model_fields["mentor_max_hints_per_session"].default == HINT_CAP
    assert _plugin_constant("mentor-hint.mjs", "MAX_PER_SESSION") == HINT_CAP
    setting = [p for p in _paragraphs(CONFIGURATION) if "`LOOM_MENTOR_MAX_HINTS_PER_SESSION`" in p]
    assert len(setting) == 1 and HINT_COUNT_WORDS in setting[0]

    texts = {
        "the mentor reference": (MENTOR_SKILL / "reference.md", "| a successful tool result |"),
        "the hook reference": (PLUGIN / "hooks" / "HOOKS.md", "- **loom-mentor-hint.**"),
    }
    unsaid = []
    for where, (path, start) in texts.items():
        entry = [p for p in _paragraphs(path) if p.startswith(start)]
        assert len(entry) == 1, f"{where} no longer has one text that starts {start!r}"
        # A table row says it in its last cell. The hook reference also gives the hook's
        # own cap, in another sentence.
        said = cells(entry[0])[-1] if start.startswith("|") else entry[0]
        counted = [s for s in said.split(". ") if HINT_COUNT_WORDS in s]
        if not counted or not re.search(rf"\b{HINT_CAP_WORDS}\b", counted[0]):
            unsaid.append(where)
    assert unsaid == [], f"{unsaid} do not say where the server counts, up to its default"

    for name in ("SKILL.md", "reference.md"):
        text = " ".join((MENTOR_SKILL / name).read_text(encoding="utf-8").split())
        once = [s for s in re.split(r"[.;] ", text) if HINT_ONCE_WORDS in s]
        assert all(HINT_ONCE_BY in s for s in once), f"{name}: {once}"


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


def test_every_token_row_is_carried_or_refused_alike_by_the_commands_and_the_sdk() -> None:
    """Fails when the `loom` commands or the Python SDK carry a token of the table the
    plugins refuse, or refuse one they carry: the plugin's test holds its own rule to
    the same rows."""
    rows = json.loads(TOKEN_ROWS.read_text(encoding="utf-8"))["rows"]
    assert {row["carried"] for row in rows} == {True, False}
    for row in rows:
        token, carried = row["token"], row["carried"]
        assert (token_refusal(token, "LOOM_API_KEY") == "") is carried, ascii(token)
        assert _header_text(token) is carried, ascii(token)


def test_the_plugin_refuses_a_token_in_the_commands_sentence() -> None:
    """Fails when the line the plugins refuse a token with no longer holds the sentence
    the `loom` commands refuse one with, after the name of its source."""
    source = (PLUGIN / "lib" / "loom-client.mjs").read_text(encoding="utf-8")
    assert "Loom: the token from ${source} " + _NOT_HEADER_TEXT + "`" in source


def test_the_plugin_tests_read_the_shared_tables() -> None:
    """Fails when the plugin's test of its token rule, of its repository address rule or
    of the text a hook hands its host stops reading the table the server's and the SDK's
    rules are held to, so the plugin could keep a table of its own."""
    tests = PLUGIN / "tests"
    for table, readers in (
        (TOKEN_ROWS, ("plugin-options.test.mjs",)),
        (
            REFERENCE_ROWS,
            ("code-shunt.test.mjs", "repo-identity.test.mjs", "fork-upstream.test.mjs"),
        ),
        (HOOK_TEXT_ROWS, ("host-text.test.mjs",)),
    ):
        assert table.is_file()
        for reader in readers:
            text = (tests / reader).read_text(encoding="utf-8")
            assert f"tests/fixtures/{table.name}" in text, reader


def test_the_plugin_identity_test_reads_the_shared_identities() -> None:
    """Fails when the text of the plugin's test of a repository's identity no longer
    reads the `identities` section of the shared table under a name, no longer walks its
    rows as [reference, host/owner/name] pairs, or no longer compares the
    `host/owner/name` the plugin derives from a row's reference with the row's. The
    server's and the Python SDK's reductions are held to the same section
    (tests/unit/test_checkout.py), so without that comparison the plugins could derive
    another `host/owner/name` from a reference than the server, and tag a checkout with
    another `repo:<id>`. This case reads the test's text and runs no plugin code: the
    Node case is what holds the reduction to the rows."""
    assert json.loads(REFERENCE_ROWS.read_text(encoding="utf-8"))["identities"]
    text = (PLUGIN / "tests" / "repo-identity.test.mjs").read_text(encoding="utf-8")
    assert f"tests/fixtures/{REFERENCE_ROWS.name}" in text
    # The key is read under a name, and a case walks the rows under that name.
    read = re.search(r"\bidentities: (\w+)", text)
    assert read, "repo-identity.test.mjs no longer reads the identities key"
    walk = re.search(rf"for \(const \[(\w+), (\w+)\] of {read.group(1)}\) \{{", text)
    assert walk, "no case walks the identities rows as pairs"
    # After the walk's opening line, in the rest of the file (the search does not stop
    # at the walk's end), the plugin's host/owner/name of the reference is held to the row's.
    reference, named = walk.groups()
    body = text[walk.end() :]
    derived = re.search(rf"const (\w+) = repoIdentity\({reference}\);", body)
    assert derived, "the walk no longer derives the identity of a row's reference"
    compared = rf'assert\.equal\({derived.group(1)}\?\.canonical \?\? "", {named}\b'
    assert re.search(compared, body), "the walk no longer compares the identity with the row's"


def test_the_shared_tables_write_every_odd_character_as_an_escape() -> None:
    """Fails when a line of a shared table holds a raw character outside printable
    ASCII: one that is drawn as a space or as nothing reads as another row."""
    for table in (TOKEN_ROWS, REFERENCE_ROWS, HOOK_TEXT_ROWS):
        # Split at line feeds alone: `splitlines` would also cut at a raw U+0085 or U+2028.
        lines = table.read_text(encoding="utf-8").split("\n")
        raw = [n for n, line in enumerate(lines, 1) if not re.fullmatch(r"[\x20-\x7e]*", line)]
        assert raw == [], f"{table.name}: lines {raw}"


def _escaped_in_a_tool_result(char: str) -> bool:
    """Whether the text of a tool result holds `char` as an escape: a C0 control, which
    JSON itself escapes, or a character `json_literal` escapes where JSON writes it raw."""
    return ord(char) < 0x20 or json_literal(char) != json.dumps(char, ensure_ascii=False)


def _hook_escape(char: str) -> str:
    """`char` as the plugins' hooks write an escape, the form JSON writes: each of its
    UTF-16 units as `\\uXXXX`, two of them for a code point past U+FFFF."""
    units = char.encode("utf-16-be")
    return "".join(f"\\u{units[i] << 8 | units[i + 1]:04x}" for i in range(0, len(units), 2))


def test_a_hook_text_row_escapes_what_the_mcp_transport_escapes() -> None:
    """Fails when a row of the hook text table writes a character as an escape that the
    MCP transport writes raw in a tool result, or writes raw one the transport escapes,
    the tab, the line feed and a carriage return before a line feed apart, or writes an
    escape in another form than the transport's: a memory would then read one way
    through a tool and another through a hook."""
    rows = json.loads(HOOK_TEXT_ROWS.read_text(encoding="utf-8"))["rows"]

    def escapes(text: str, at: int) -> bool:
        kept = text[at] in "\t\n" or text[at : at + 2] == "\r\n"
        return not kept and _escaped_in_a_tool_result(text[at])

    for text, shown in rows:
        expected = "".join(_hook_escape(c) if escapes(text, i) else c for i, c in enumerate(text))
        assert shown == expected, ascii(text)
    escaped = {c for text, _ in rows for i, c in enumerate(text) if escapes(text, i)}
    # The escape is the transport's own, but for a control JSON has a two-character form for.
    for char in escaped:
        literal = json_literal(char)[1:-1]
        assert _hook_escape(char) == literal or len(literal) == 2, ascii(char)
    # One row at least for each kind the transport escapes, and rows that stay as written.
    for kind in (
        "\u202e",
        "\u200b",
        "\U000e0049",
        "\ufe0f",
        "\ufeff",
        "\x85",
        "\x7f",
        "\x1b",
        "\u2028",
        "\r",
    ):
        assert kind in escaped, ascii(kind)
    kept = {c for text, shown in rows if text == shown for c in text}
    assert set(_KEPT_CONTROLS) <= kept
    assert any(ord(c) > 0x7E for c in kept)
