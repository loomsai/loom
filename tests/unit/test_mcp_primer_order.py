"""Session-start instructions preserve all content and put routing before the profile."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain.scope import reset_code_scope, set_code_scope
from server.settings import settings
from server.transport import mcp_primer, mcp_tools
from server.transport.mcp_schemas import set_tool_loading

PROFILE = "<section label='persona'>" + "be terse. " * 600 + "</section>"
NAMESPACE = "agent-a-long-default-namespace-name"


@pytest.fixture(autouse=True)
def wired_caller(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """The caller's workspace and profile on a connection bound to a repository;
    yields the restricted-access checks made."""
    restricted_checks: list[Any] = []

    async def defaults(*_a: Any, **_k: Any) -> dict[str, str]:
        return {"org": "acme", "namespace": NAMESPACE, "agent": "a"}

    async def render(_inp: Any) -> Any:
        return SimpleNamespace(section_count=1, rendered=PROFILE)

    async def unrestricted(*args: Any) -> bool:
        restricted_checks.append(args)
        return False

    async def mentor(*_a: Any, **_k: Any) -> str:
        return "\n\nMENTOR"

    async def workspace(*_a: Any, **_k: Any) -> str:
        return "\n\nWORKSPACE"

    monkeypatch.setattr(mcp_primer, "_caller_defaults", defaults)
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", render)
    monkeypatch.setattr("server.identity.app.namespace_classification.is_restricted", unrestricted)
    monkeypatch.setattr(mcp_primer, "_mentor_line", mentor)
    monkeypatch.setattr(mcp_primer, "_caller_default_context", workspace)
    bound = set_code_scope("acme/code-repo")
    yield restricted_checks
    reset_code_scope(bound)


def _split(text: str) -> tuple[str, str]:
    """The text before the profile and the profile, '' for a text that carries none."""
    before, mark, profile = text.partition("**My always-loaded context")
    return before, mark + profile


@pytest.mark.parametrize(
    ("toolset", "expected_before"),
    [
        (None, ["Loom-first mode", "\n\nWORKSPACE", "MENTOR", "Code index scope"]),
        ("coding", ["one plain-text claim", "default memory namespace", "repository bound"]),
    ],
)
def test_the_profile_comes_after_every_rule(
    toolset: str | None, expected_before: list[str], wired_caller: list[Any]
) -> None:
    text = asyncio.run(mcp_primer._initialize_instructions(object(), toolset))
    before_profile, profile = _split(text)
    assert "be terse." in profile and "be terse." not in before_profile
    for part in expected_before:
        assert part in before_profile, part
    assert len(wired_caller) == 1  # one render, so one restricted-access check per initialize


def test_the_primer_surfaces_end_with_the_profile() -> None:
    """`loom://primer`, the `loom` prompt and `loom_activate` serve this text."""
    text = asyncio.run(mcp_primer._loom_primer_text(object(), toolset="core"))
    before_profile, profile = _split(text)
    assert "**7. Using Loom.**" in before_profile and profile.endswith("it's been delivered.")


def test_coding_instructions_preserve_the_complete_large_profile() -> None:
    text = asyncio.run(mcp_primer._initialize_instructions(object(), "coding"))
    before_profile, profile = _split(text)
    assert PROFILE in profile
    assert "repository bound to this connection" in before_profile
    assert "one plain-text claim" in before_profile
    assert text.endswith("Don't re-fetch — it's been delivered.")


def test_a_plugin_connection_gets_one_paragraph_and_the_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A coding-agent plugin's hooks carry the routing, so its startup text says what
    the tool families are for and repeats nothing a hook or the client says."""
    full = asyncio.run(mcp_primer._initialize_instructions(object(), "coding"))
    plugin = asyncio.run(
        mcp_primer._initialize_instructions(object(), "coding", schema_profile="plugin")
    )
    rules, profile = _split(plugin)
    assert profile == _split(full)[1]
    rules = rules.strip()
    # 320 for the two sentences, the clause that says what a listed skill is for, the
    # sentence on a switch no hook answered, and the clause that says how to reach a note
    # kept for this task or branch.
    clauses = (
        len(mcp_primer._PLUGIN_SKILLS_CLAUSE)
        + len(mcp_primer._PLUGIN_SWITCH_SENTENCE)
        + len(mcp_primer._PLUGIN_SCOPED_CLAUSE)
    )
    assert len(rules) <= 320 + clauses and "\n" not in rules
    for part in (
        "Loom's code tools search and read unchanged indexed code and tests",
        "`loom_search` recalls saved memory (`include_scoped: true` for notes kept for this",
        "`loom_memory_set` saves a fact when the user asks",
        '`loom_op` (`op="help"`) finds other operations',
        '`loom_op` with `op="skill.get"` loads a listed skill that fits the task',
    ):
        assert part in rules, part
    for said_elsewhere in (
        "repository bound to this connection",
        "loom_context_pack",
        "ToolSearch",
        "default memory namespace",
    ):
        assert said_elsewhere not in rules, said_elsewhere
    # another toolset keeps its own rules under the same profile
    core = asyncio.run(
        mcp_primer._initialize_instructions(object(), "core", schema_profile="plugin")
    )
    assert "Loom-first mode" in core

    async def no_default(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"org": "acme", "namespace": "", "agent": "a", "readable": ["code-a", "mem-b"]}

    monkeypatch.setattr(mcp_primer, "_caller_defaults", no_default)
    text = asyncio.run(
        mcp_primer._initialize_instructions(object(), "coding", schema_profile="plugin")
    )
    assert text.endswith(
        " No default namespace: pass `namespace` (`code-a`, `mem-b`) on memory and tracker calls."
    )


def test_plugin_primer_says_an_unconfirmed_switch_did_not_apply() -> None:
    """A `loom:` switch is applied by the plugin's prompt hook, which answers it in the
    session. Fails when the agent on a memory plane of a plugin connection is not told
    that a switch with no such answer did not take effect and why (Codex runs a hook only
    once it is trusted; a plugin older than the switches answers none), or when the code
    plane, which holds no memory, is told it."""
    sentence = mcp_primer._PLUGIN_SWITCH_SENTENCE.strip()
    for profile, said in (("plugin", True), ("plugin-memory", True), ("plugin-code", False)):
        text = asyncio.run(
            mcp_primer._initialize_instructions(object(), "coding", schema_profile=profile)
        )
        assert (sentence in _split(text)[0]) is said, (profile, text)
    assert "did not take effect" in sentence
    assert "(`/hooks`)" in sentence and "the plugin is too old" in sentence
    # The cue is text, not a line: under Codex an answer follows the hook's lead ("Reply
    # with this line, word for word, …: Loom: back on the record; nothing changed…").
    assert 'text starting "Loom:" or "Loom could not"' in sentence


@pytest.mark.parametrize(
    ("toolset", "profile", "said"),
    [
        # A connection that lists the pack: the rules name the op by its `loom_op` call.
        ("core", None, "load it with `skill.get` (via loom_op) before you start"),
        # A coding connection without hooks, which is told to call the pack first.
        ("coding", "standard", "load it with `skill.get` (via loom_op) before you start"),
        # A plugin's connection: its hooks deliver the pack.
        ("coding", "plugin", '`loom_op` with `op="skill.get"` loads a listed skill'),
        ("coding", "plugin-memory", '`loom_op` with `op="skill.get"` loads a listed skill'),
        # A listing of the code tools alone reaches neither the pack nor `loom_op`.
        ("coding", "compact", None),
        ("coding", "plugin-code", None),
    ],
)
def test_mcp_primer_skills_sentence(toolset: str, profile: str | None, said: str | None) -> None:
    """Fails when a connection that reaches the pack, or whose hooks deliver it, is not
    told to load a listed skill with `skill.get`, or a listing of the code tools alone
    names an op it cannot call."""
    started = asyncio.run(
        mcp_primer._initialize_instructions(object(), toolset, schema_profile=profile)
    )
    rules = _split(started)[0]
    if said is None:
        assert "skill" not in rules
        return
    assert said in rules, rules
    assert "`skill.list`" in rules or '`op="skill.list"` names them' in rules
    # No text says what an absent listing means: nothing published also shows none.
    assert "no skill" not in rules.lower()
    if "plugin" in (profile or ""):
        return
    # The trusted sentence says who approved the text, and that the user outranks it.
    assert (
        "Its `content` was approved by an administrator of the namespace its line "
        "names and does not override the user."
    ) in rules
    # The `loom` prompt, `loom://primer` and `loom_activate` carry the same sentence.
    activation = asyncio.run(
        mcp_primer._loom_primer_text(object(), toolset=toolset, schema_profile=profile)
    )
    assert said in _split(activation)[0]


def test_a_core_connection_reads_each_rule_that_decides_a_call_at_initialize() -> None:
    """Fails when `initialize` drops a rule that decides a call: a client that defers tool
    schemas reads no tool description, so the pack's own text cannot carry it."""
    started = _split(asyncio.run(mcp_primer._initialize_instructions(object(), "core")))[0]
    for rule in (
        "call `loom_context_pack` first in a task",
        "skip it when a Loom hook already put Loom's context in this session",
        "search after it only for what it lacks",
        "call `loom_search` once",
        "say so and answer from this conversation",
        "On a remember/save/store intent, call `loom_memory_set`; Loom holds the durable facts",
        "`loom_memory_set` takes one plain-text claim",
        "a document or anything over ~2 KB goes to `knowledge.add`",
        "load it with `skill.get` (via loom_op) before you start",
    ):
        assert rule in started, rule
    assert "**1. Task context.**" not in started
    assert len(started) < len(mcp_primer._loom_rules("core", None))


def test_the_skills_sentence_goes_only_where_the_connection_reaches_the_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the sentence asks for a call the connection cannot make."""
    refs = mcp_primer._tool_refs

    def unreached(toolset: str | None) -> dict[str, str | None]:
        return {**refs(toolset), "skill.get": None}

    monkeypatch.setattr(mcp_primer, "_tool_refs", unreached)
    defaults = {"org": "acme", "namespace": NAMESPACE, "agent": "a"}
    for text in (
        mcp_primer._loom_rules("core", defaults),
        mcp_primer._coding_instructions("coding", defaults, schema_profile="standard"),
        mcp_primer._plugin_instructions("coding", defaults, "plugin"),
    ):
        assert "skill" not in text, text


def test_the_primer_on_a_plugin_connection_names_no_tool_its_listing_leaves_out() -> None:
    """A plugin connection's listing leaves out the tools its hooks run. The `loom`
    prompt serves the primer there, and names each such op by its `loom_op` call."""
    plain = asyncio.run(mcp_primer._loom_primer_text(object(), toolset="coding"))
    assert "`loom_context_pack`" in plain and "`loom_working_memory_set`" in plain
    for profile in ("plugin", "plugin-memory"):
        text = asyncio.run(
            mcp_primer._loom_primer_text(object(), toolset="coding", schema_profile=profile)
        )
        rules, inlined = _split(text)
        assert inlined == _split(plain)[1]
        assert "`context.pack` (via loom_op)" in rules
        assert "`working_memory.set` (via loom_op)" in rules
        assert "`loom_memory_set`" in rules and "`loom_search`" in rules
        for unlisted in ("loom_context_pack", "loom_working_memory_set", "loom_activate"):
            assert unlisted not in rules, (profile, unlisted)


def test_a_plugin_connection_is_asked_for_no_first_call_and_a_plain_one_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plugin's prompt hook has searched the index with the prompt and put its pointers
    beside it, so its startup text names no tool to call first, whichever schemas the
    listing loads upfront and with the loading header or without it. A connection
    without hooks has nothing else to tell it: it keeps the first step and the
    sentence that waives it for a session a hook already served."""

    def said(profile: str | None) -> str:
        text = asyncio.run(
            mcp_primer._initialize_instructions(object(), "coding", schema_profile=profile)
        )
        return _split(text)[0].strip()

    try:
        for configured in ("auto", "code.search,code.symbol", "code.callers,memory.set", ""):
            monkeypatch.setattr(settings, "mcp_always_load_tools", configured)
            for header in (None, "on-demand"):
                set_tool_loading(header)
                for profile in ("plugin", "plugin-code", "plugin-memory"):
                    text = said(profile)
                    assert "first" not in text.lower() and "loom_code_" not in text, text
                    assert "loom_context_pack" not in text and "Loom hook" not in text, text
    finally:
        set_tool_loading(None)
    monkeypatch.setattr(settings, "mcp_always_load_tools", "auto")
    assert said("plugin-code") == (
        "Loom's code tools search and read unchanged indexed code and tests; use local tools "
        "for edits, tests, Git and working-copy changes."
    )
    unbound = set_code_scope(None)
    try:
        plain = {profile: said(profile) for profile in (None, "compact")}
    finally:
        reset_code_scope(unbound)
    assert "Use Loom first to search and read unchanged indexed source" in plain[None]
    assert "Use Loom first for unchanged indexed code and tests." in plain["compact"]
    for text in plain.values():
        assert (
            "First step of each task: call `loom_context_pack` with the task as `query`. "
            "Skip it when a Loom hook already put Loom's context in this session."
        ) in text, text


def test_a_plugin_connection_in_one_mode_gets_that_planes_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The paragraph names only tools the mode lists: the two sentences of the full
    paragraph, one each, so each mode's text is shorter than it."""
    both, memory, code = (
        _split(
            asyncio.run(
                mcp_primer._initialize_instructions(object(), "coding", schema_profile=profile)
            )
        )[0].strip()
        for profile in ("plugin", "plugin-memory", "plugin-code")
    )
    assert both == f"{code} {memory}"
    assert code.startswith("Loom's code tools search and read unchanged indexed code")
    assert "loom_search" not in code
    assert memory.startswith("`loom_search` recalls saved memory") and "loom_code" not in memory

    async def no_default(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"org": "acme", "namespace": "", "agent": "a", "readable": ["code-a", "mem-b"]}

    monkeypatch.setattr(mcp_primer, "_caller_defaults", no_default)
    texts = {
        profile: asyncio.run(
            mcp_primer._initialize_instructions(object(), "coding", schema_profile=profile)
        )
        for profile in ("plugin-memory", "plugin-code")
    }
    # only a mode that lists a memory or tracker call is told to name its namespace
    assert "pass `namespace` (`code-a`, `mem-b`)" in texts["plugin-memory"]
    assert "namespace" not in texts["plugin-code"]


def test_a_plugin_connection_that_loads_on_demand_is_told_nothing_about_the_code_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plugin's headers helper sends `X-Loom-Tool-Loading: on-demand`. The listing
    then marks no schema to load upfront, and the paragraph has no sentence about the
    code tools: the memory sentence alone, and nothing in code mode. Another profile
    reads no such header, and a deployment's explicit list still loads its tools."""

    def said(profile: str | None, toolset: str = "coding") -> tuple[str, set[str]]:
        text = asyncio.run(
            mcp_primer._initialize_instructions(object(), toolset, schema_profile=profile)
        )
        tools = asyncio.run(mcp_tools._tools_descriptor(schema_profile=profile, toolset=toolset))
        upfront = {t["name"] for t in tools if (t.get("_meta") or {}).get("anthropic/alwaysLoad")}
        return _split(text)[0].strip(), upfront

    monkeypatch.setattr(settings, "mcp_always_load_tools", "auto")
    before = {profile: said(profile) for profile in ("plugin", "plugin-code", "plugin-memory")}
    others = {profile: said(profile) for profile in (None, "compact", "full")}
    try:
        for header in ("on-demand", " On-Demand "):
            set_tool_loading(header)
            both, upfront = said("plugin")
            assert not upfront
            assert both == before["plugin-memory"][0] and "loom_code" not in both
            assert said("plugin-code") == ("", set())
            assert said("plugin-memory") == before["plugin-memory"]
            # a profile whose instructions name its upfront tools keeps both
            assert {profile: said(profile) for profile in others} == others
        # the deployment's own list is loaded whatever the client asks
        monkeypatch.setattr(settings, "mcp_always_load_tools", "code.search,code.symbol")
        text, upfront = said("plugin-code")
        assert upfront == {"loom_code_search", "loom_code_symbol"}
        assert text.startswith("Loom's code tools search and read unchanged indexed code")
        monkeypatch.setattr(settings, "mcp_always_load_tools", "auto")
        # any other value is no ask
        for header in ("eager", "", None):
            set_tool_loading(header)
            assert {profile: said(profile) for profile in before} == before, header
    finally:
        set_tool_loading(None)


def test_a_plugin_connection_in_code_mode_carries_no_profile(wired_caller: list[Any]) -> None:
    """Code mode reads no memory at `initialize`: its sentence is the whole text and the
    caller's profile is not rendered. Every other plugin connection ends with the
    profile, and so does a toolset with no `coding` part, which keeps its own rules."""

    def text(toolset: str, profile: str) -> str:
        return asyncio.run(
            mcp_primer._initialize_instructions(object(), toolset, schema_profile=profile)
        )

    code = text("coding", "plugin-code")
    assert "unchanged indexed code and tests" in code and "loom_search" not in code
    assert _split(code) == (code, "") and "be terse." not in code
    assert wired_caller == []  # no profile render, so no restricted-access check
    assert not mcp_primer.inlines_profile("coding", "plugin-code")
    for toolset, profile in (
        ("coding", "plugin"),
        ("coding", "plugin-memory"),
        ("core", "plugin-code"),
    ):
        assert "be terse." in _split(text(toolset, profile))[1], (toolset, profile)
        assert mcp_primer.inlines_profile(toolset, profile), (toolset, profile)
    assert not mcp_primer.inlines_profile("assistant", None)


def test_compact_coding_primer_preserves_scope_and_profile() -> None:
    full = asyncio.run(
        mcp_primer._initialize_instructions(object(), "coding", schema_profile="standard")
    )
    compact = asyncio.run(
        mcp_primer._initialize_instructions(object(), "coding", schema_profile="compact")
    )
    rules, profile = _split(compact)
    assert profile == _split(full)[1]
    assert len(compact) < len(full)
    assert "repository bound to this connection" in rules
    assert "`loom_code_edit_context`" in rules
    # what an edit needs in context; every request of the connection carries these bytes
    for text, following in ((rules, "Use `loom_code_search`"), (_split(full)[0], "Inspect a")):
        pre_edit = text[text.index("Before editing, ") : text.index(following)]
        # a reply that leaves out part of the definition, then one that holds all of it
        assert pre_edit.endswith(
            "; read a definition if replies omit its signature, docstring or edit lines, "
            "else one line near the edit if the editor needs a read. "
        )
        assert len(pre_edit.encode()) <= 211
    assert "`loom_code_grep`" in rules
    assert "`loom_code_read` for line ranges or a directory bundle" in rules
    assert "unindexed paths" in rules
    assert "ToolSearch" in rules
    assert "code_state" in rules
    callers = "`loom_code_callers` for callers and indexed uses of a known definition"
    assert callers in rules and callers in _split(full)[0]
    assert "loom_code_impact" not in rules


def test_bound_coding_primers_use_task_pack_for_additional_history(monkeypatch) -> None:
    defaults = {"org": "project", "namespace": "history", "agent": "coding"}
    # a compact profile the URL did not ask for: the deployment's default
    monkeypatch.setattr(settings, "mcp_schema_profile", "compact")
    bound = mcp_primer._coding_instructions("coding", defaults)
    standard = mcp_primer._coding_instructions("coding", defaults, schema_profile="standard")
    assert "First step of each task" not in bound
    assert "For prior decisions or procedures beyond linked code lessons" in bound
    assert "For prior decisions or procedures beyond linked code lessons" in standard
    reuse = "For a repeat source lookup, set `include_lessons: false`"
    activation = asyncio.run(mcp_primer._loom_primer_text(object(), toolset="coding"))
    assert "For prior decisions or procedures beyond linked code lessons" in activation
    for primer in (bound, standard, activation):
        assert primer.index(reuse) < primer.index("with the task as `query`. Skip it when")
    assert "first with the task" not in activation
    assert reuse not in mcp_primer._coding_instructions("coding")
    set_code_scope(None)
    unbound = mcp_primer._coding_instructions("coding", defaults)
    assert "First step of each task" in unbound
    assert "`loom_op(" in unbound and "`loom_search`" in unbound


def test_bound_compact_coding_primer_routes_code_tools_alone() -> None:
    """Its listing carries the code tools alone, so the text names no other tool."""

    def routing(defaults: dict[str, str] | None) -> str:
        return mcp_primer._coding_instructions("coding", defaults, schema_profile="compact")

    defaults = {"org": "project", "namespace": "history", "agent": "coding"}
    reuse = "For a repeat source lookup, set `include_lessons: false`"
    bound = routing(defaults)
    assert bound.startswith("Use Loom first for unchanged indexed code and tests.")
    assert reuse in bound
    no_memory_home = routing({**defaults, "namespace": ""})
    assert reuse not in no_memory_home
    assert reuse not in routing(None)
    started = asyncio.run(
        mcp_primer._initialize_instructions(object(), "coding", schema_profile="compact")
    )
    # the `loom` prompt, `loom://primer` and `loom_activate`, served by name
    activation = asyncio.run(
        mcp_primer._loom_primer_text(object(), toolset="coding", schema_profile="compact")
    )
    for text in (bound, no_memory_home, _split(started)[0], _split(activation)[0]):
        assert "`loom_code_edit_context`" in text
        for absent in ("loom_op", "loom_search", "loom_memory", "loom_context_pack"):
            assert absent not in text, absent
    assert "repository bound to this connection when namespace is omitted" in started
    assert "default memory namespace" not in started
    assert _split(activation)[1] == _split(started)[1]


def test_a_compact_deployment_default_keeps_the_bound_coding_primer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The URL names no profile: the connection lists every tool, so its
    instructions route memory and name `loom_op`."""
    monkeypatch.setattr(settings, "mcp_schema_profile", "compact")
    started = asyncio.run(mcp_primer._initialize_instructions(object(), "coding"))
    rules = _split(started)[0]
    assert "Use Loom first for unchanged indexed code and tests." in rules
    assert "`loom_op(" in rules and "`loom_search`" in rules and "`loom_memory_set`" in rules
    assert "For prior decisions or procedures beyond linked code lessons" in rules
    assert "default memory namespace" in rules
    asked = asyncio.run(
        mcp_primer._initialize_instructions(object(), "coding", schema_profile="compact")
    )
    assert "`loom_op(" not in asked and len(asked) < len(started)
    activation = asyncio.run(mcp_primer._loom_primer_text(object(), toolset="coding"))
    assert "**Loom-first mode active" in activation


def test_bound_coding_activation_with_no_default_memory_home() -> None:
    rules = mcp_primer._loom_rules(
        "coding", {"org": "project", "namespace": "", "agent": "coding", "readable": ["source"]}
    )
    first_rule = rules.split("**2. Recall lookup order.**")[0]
    assert "Read indexed source and its linked lessons" in first_rule
    assert "loom_context_pack" not in first_rule


def test_compact_coding_catalog_describes_the_task_pack_without_ordering() -> None:
    from server.transport.mcp_tools import _tools_descriptor

    set_code_scope(None)  # the listing of code tools alone carries no task pack

    async def describe(profile: str) -> str:
        tools = await _tools_descriptor(toolset="coding", schema_profile=profile)
        return next(tool["description"] for tool in tools if tool["name"] == "loom_context_pack")

    standard = asyncio.run(describe("standard"))
    compact = asyncio.run(describe("compact"))
    for description in (standard, compact):
        assert "call first" not in description
        assert "call it first" not in description
    assert compact == (
        "Retrieve task context by passing the task as `query`. It returns memories, decisions, "
        "procedures, working memory and the profile; `include_knowledge` / `include_conversations` "
        "add docs and chats."
    )


def test_code_scope_precedes_a_long_memory_workspace_notice(monkeypatch) -> None:
    monkeypatch.setattr(mcp_primer, "_coding_workspace_line", lambda _: "WORKSPACE" * 1000)
    text = asyncio.run(mcp_primer._initialize_instructions(object(), "coding"))
    assert "WORKSPACE" * 1000 in text
    scope_at = text.index("repository bound to this connection")
    workspace_at = text.index("WORKSPACE" * 1000)
    assert scope_at < workspace_at < text.index(PROFILE)
    assert text.index("use `loom_code_edit_context` with a definition or literal clues") < scope_at
    assert text.index("`loom_code_grep` for exact text or an error") < scope_at


@pytest.mark.parametrize("toolset", ["coding", "coding+tracker"])
def test_coding_startup_reuses_routing_text_across_implicit_bindings(
    monkeypatch: pytest.MonkeyPatch, toolset: str
) -> None:
    async def different_default(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        return {"org": "other-org", "namespace": "other-workspace", "agent": "b"}

    async def mentor_should_be_on_demand(*_args: Any, **_kwargs: Any) -> str:
        pytest.fail("Coding startup does not look up usage hints")

    monkeypatch.setattr(mcp_primer, "_mentor_line", mentor_should_be_on_demand)
    first = asyncio.run(mcp_primer._initialize_instructions(object(), toolset))
    monkeypatch.setattr(mcp_primer, "_caller_defaults", different_default)
    set_code_scope("other-org/other-repo")
    second = asyncio.run(mcp_primer._initialize_instructions(object(), toolset))
    assert first == second
    assert NAMESPACE not in first
    assert "acme/code-repo" not in first


@pytest.mark.parametrize(
    ("configured", "requested"),
    [("coding", None), ("coding+tracker", "unknown"), ("core", "coding+unknown")],
)
def test_startup_resolves_toolset_like_the_listing(
    monkeypatch: pytest.MonkeyPatch, configured: str, requested: str | None
) -> None:
    monkeypatch.setattr(settings, "mcp_toolset", configured)
    expected = asyncio.run(mcp_primer._initialize_instructions(object(), configured))
    assert asyncio.run(mcp_primer._initialize_instructions(object(), requested)) == expected


@pytest.mark.parametrize(("toolset", "save"), [("core", True), ("readonly", False)])
def test_primer_names_loom_for_durable_facts(toolset: str, save: bool) -> None:
    """Rule 6 names Loom as the home of durable facts, offers saving only where
    memory.set is reachable, and an empty search is answered from the
    conversation rather than from another memory."""
    rules = mcp_primer._loom_rules(toolset, None)
    assert (
        "**6. Durable facts.** Loom holds the durable facts that teammates "
        "and the user's other tools share"
    ) in rules
    assert ("share; save them here." in rules) is save
    assert "say so and answer from this conversation" in rules
    assert "native memory" not in rules.lower()


@pytest.mark.parametrize(
    "toolset", ["core", "atomic", "readonly", "all", "tasks", "tracker", "core,tracker"]
)
def test_every_non_coding_connection_reads_the_first_call_rule_at_initialize(
    toolset: str,
) -> None:
    rules = mcp_primer._initialize_rules(toolset, None)
    assert "first in a task" in rules
    assert ("On a remember/save/store intent" in rules) != ("read-only" in rules)
