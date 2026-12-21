"""A coding-agent plugin skill's text as it reads where the plugin is not installed.

The Claude Code plugin's skills (`integrations/claude-code-plugin/skills/`) are
the one source of Loom's guidance for an agent. Parts of that text hold only
inside the plugin: what a hook captures, shows or blocks, the session primer a
hook prints, a slash command, a script the plugin ships, a skill the copy does
not carry. `portable(skill)` returns the skill's files with those parts
replaced by what is true for a client that has only Loom's MCP tools or HTTP
API. `standalone_skills.py` imports it. The copies the MCP transport serves
keep a table of their own (`SERVED` in `served_skills.py`), so a plugin-only
sentence added to `loom-memory` or `loom-code` needs an entry in both.

`EDITS` is that difference. An edit names exact source text, so a source
change that moves or rewords an anchor stops the generator with the anchor
named, and `plugin_only` refuses any output that still names a hook, the
primer, the plugin, a slash command, a script or an absent skill: a new
plugin-only sentence in a source skill fails the `--check` until an edit
covers it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

from scripts.codegen.common import ROOT

SOURCE = ROOT / "integrations" / "claude-code-plugin" / "skills"
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n+", re.DOTALL)
# What only the plugin gives: its hooks, the primer they print, the plugin
# itself, its slash commands (`/loom-…`, `/clickhouse-loom:…`, `/loom:…`,
# `$loom-…`) and its scripts.
_PLUGIN_ONLY = r"\bhooks?\b|\bprimer\b|\bplugin|/clickhouse-loom:|[/$]loom[-:]|\.mjs\b|\.sh\b"


class Edit(NamedTuple):
    """Replace `old`, found exactly once, with `new`. With `until`, the span
    from `old` through the first `until` after it is replaced."""

    old: str
    new: str = ""
    until: str = ""


_STATUS_CHECKS = """\
## Check in this order; the first failure is the cause

1. **Connection and token.** Call `namespace.list_mine` (an op with no tool
   in your list runs through `loom_op {op, arguments}`). No Loom tool at all
   means the client has no Loom MCP entry, or it is switched off: the user
   adds or reconnects it. A network error means nothing answers at the
   server's URL: the user checks the URL in the client's entry. An
   `unauthenticated` answer, or HTTP 401 or 403, means the server rejects
   the token or it expired: the user gets a new one from Settings → Tokens
   in the dashboard and puts it in the client's entry.
2. **Grant.** The reply lists each namespace the token reaches with its
   `role`. A `viewer` cannot write: the user asks for a writer grant, or
   names a namespace the token can write.
3. **Version.** `mentor.guide` answers the server's `version` (over HTTP,
   `GET /v1/health` answers it without a token). A skill copied from an
   older version can name an op or a field the server no longer takes: when
   this file states a version older than the server's, say so.
4. **The memory.** `memory.get` on its key, or one `loom_search`. `abstain`
   means nothing was saved under those words in the namespaces searched.
5. **Code answers.** Where the user has the `loom` CLI, running
   `loom doctor --client` in the checkout says whether the client's reads
   and searches there are answered from Loom's code index or run locally.
   For `unknown` or `capped`, give the fix the line names (most often push
   or pull).
"""

# "<skill>/<file>" -> the edits that make it portable. A skill's files are the
# ones listed here: a script or a file with no entry is not carried.
EDITS: dict[str, tuple[Edit, ...]] = {
    "loom-memory/SKILL.md": (
        Edit(
            "The plugin's hooks already capture every turn of the session: never write\n"
            "the conversation yourself. This skill",
            "Nothing captures this session for you: a fact you do not write is not\n"
            "kept. This skill",
        ),
        Edit(
            "nothing\nto read first; a Loom defect is `improve-loom-for-my-repo`.",
            "nothing\nto read first.",
        ),
        # `loom_decision_record` is a tool only in the coding listing the plugin selects.
        Edit(
            "(`decision.record` is the tool\n`loom_decision_record`)",
            "(`memory.set` is the tool\n`loom_memory_set`)",
        ),
        # Without the plugin no session start names the trunk or, under Codex, the run.
        Edit(
            "trunk code namespace (the session\n",
            "trunk code namespace\n"
            "(`primary_namespace` on its `code.repos` entry); if that write is refused for\n"
            "your role (`AUTH_INSUFFICIENT`), record it again without `namespace`, in this\n"
            "session's. Name `run_id` only for a run your `run.begin` returned.\n",
            until="gives\nyou one.\n",
        ),
        Edit(
            "the primer's `<namespace_guide>` (data its writers keep)",
            "the namespace's guide\n  (`namespace.guide_get`; data its writers keep)",
        ),
        # Without the plugin no capture runs: a user's answer in a session decides nothing.
        Edit(
            "The user decides it\n  by saying so, which the session's capture adopts, or by"
            " pinning it.",
            "The user decides it\n  by pinning it.",
        ),
        # The `loom:` switches are read by the plugin's prompt hook.
        Edit(
            "If the user asks you not to remember something or not to use memory, give\n",
            until="says so.\n\n",
        ),
        # Capture review and suggestions are reviewed through the plugin's script.
        Edit('- Memories and suggestions waiting for review: "Review" in reference.md.\n'),
    ),
    "loom-memory/reference.md": (
        Edit(
            "run `namespace.audit` and the\n`loom-optimize` skill",
            "run `namespace.audit` and show the owner its\n"
            "findings before any rework: `memory.move` keeps an old key readable\n"
            "through a redirect. When the namespace is being used as an object store,\n"
            "a `context.pack` that reads the whole namespace carries a\n"
            "`namespace_health` block; one narrowed to one user or session carries none.",
            until="both point at `/loom-optimize`.",
        ),
        Edit(" The plugin's `LOOM_PROJECT_SCOPE=tag` mode relies on this."),
        # Capture review and its script are the plugin's.
        Edit(
            "## Review: memories waiting for review\n",
            until="Relay what they print. Let a Loom line the user ignores pass.\n\n",
        ),
        Edit(
            "The plugin's Stop hook (`loom-validate-gate`) runs that call",
            "Nothing runs that call for you here. Fix the key a finding names (same key,\n"
            "`memory.set`; a conflict between two rows is settled by the namespace's\n"
            "admin, with `conflicts.resolve` or in the dashboard's Review queue), or say\n"
            "in your report why you left it.",
            until="running `/loom-optimize`, not by rewriting rows by hand.",
        ),
        Edit(
            '— the session\nprimer\'s "Team file rules … live in" line, or `primary_namespace` on\n'
            "`code.repos` —",
            "—\n`primary_namespace` on `code.repos` —",
        ),
        Edit(
            "; the pre-edit\nhook shows the rule to everyone who edits the file, as\n"
            "`Team rule (by <author>, <age>) … [id: <key>]`.",
            ", and every\nmember can read the rule there.",
        ),
        Edit("`memory.delete` that\n`[id:]` key", "`memory.delete` its\nkey"),
        Edit(
            "the primer's `<namespace_guide>`\nsection) holds",
            "`context.pack` loads it)\nholds",
        ),
    ),
    "loom-code/SKILL.md": (
        Edit(
            "If the startup primer says LOCAL-FIRST, use local grep/Read; the code guard\n"
            "stands down. Use Loom only when asked about upstream, naming the indexed commit.\n\n"
        ),
        Edit(
            "not indexed: work locally.",
            "not indexed: work locally,\n"
            "or with no checkout (a chat client) say the index does not hold it.",
        ),
        Edit(
            " Follow this routing even\n"
            "without hooks. A hook may supply evidence or redirect a local lookup; reuse that\n"
            "evidence when it answers the question."
        ),
        Edit("If a hook or the current prompt", "If the current prompt"),
        Edit(
            "Pass `namespace` when the session primer names it.",
            "Pass `namespace` when you know the repository's code namespace\n"
            "(`code.repos` lists them).",
        ),
        Edit(
            "when the\n  session primer says your checkout is behind,",
            "when\n  your checkout is at another commit,",
        ),
        Edit(
            "(Claude Code needs no `run_id`; under Codex pass the run id from the "
            "session's context)",
            "(pass `run_id`: the id your `run.begin` returned)",
        ),
    ),
    "loom-code/reference.md": (
        Edit(
            "\n\n\n> When this plugin is installed,",
            until="`git config loom.codeShunt off` turns it off.",
        ),
        Edit(" The code hook answers\n  only for files unchanged since `as_of`.", ""),
        Edit(
            " (the code hook adds the files your checkout changed as `changed_paths`)",
            ", and the files your checkout changed as `changed_paths`",
        ),
    ),
    "loom-status/SKILL.md": (
        Edit(
            "Every client-side failure is silent by design: the hooks fail open, a 401\n"
            'reads as "no memories", a viewer token makes every capture a 403 nobody\n'
            "sees. This skill diagnoses.",
            'A failure looks like silence: a 401 reads as "no memories", and a write\n'
            "with a viewer token is refused.\nThis skill diagnoses.",
        ),
        Edit(
            "`<root>` below is the installed plugin:",
            _STATUS_CHECKS.rstrip("\n"),
            until="a named off switch is no fault.",
        ),
        Edit(
            "and one next action from\n[reference.md](reference.md).",
            "and one next action, from the\nstep that failed.",
        ),
        Edit(
            "The user decides it by saying so\nin a session, which the capture adopts, or by"
            " pinning it.",
            "The user decides it by pinning it.",
        ),
    ),
}
SKILLS: tuple[str, ...] = tuple(dict.fromkeys(key.split("/")[0] for key in EDITS))


def apply(text: str, edits: tuple[Edit, ...], where: str) -> str:
    """`text` with each edit made; a `ValueError` names an anchor not found once."""
    for edit in edits:
        if text.count(edit.old) != 1:
            raise ValueError(f"{where}: {edit.old!r} is found {text.count(edit.old)} times")
        start = text.index(edit.old)
        end = start + len(edit.old)
        if edit.until:
            if edit.until not in text[end:]:
                raise ValueError(f"{where}: {edit.until!r} does not follow {edit.old!r}")
            end = text.index(edit.until, end) + len(edit.until)
        text = text[:start] + edit.new + text[end:]
    return text


def plugin_only(text: str, source: Path = SOURCE) -> list[str]:
    """The lines of `text` that hold only inside the plugin."""
    absent = sorted(p.name for p in source.iterdir() if p.is_dir() and p.name not in SKILLS)
    pattern = re.compile("|".join([_PLUGIN_ONLY, *map(re.escape, absent)]), re.IGNORECASE)
    return [line.strip() for line in text.splitlines() if pattern.search(line)]


def portable(skill: str, source: Path = SOURCE) -> dict[str, str]:
    """File name -> portable text for one skill; `SKILL.md` comes without its
    frontmatter, which the publisher writes."""
    files: dict[str, str] = {}
    for key, edits in EDITS.items():
        name, _, file = key.partition("/")
        if name != skill:
            continue
        text = (source / key).read_text(encoding="utf-8")
        text = apply(_FRONTMATTER.sub("", text) if file == "SKILL.md" else text, edits, key)
        if left := plugin_only(text, source):
            raise ValueError(f"{key}: still plugin-only after its edits: {left}")
        files[file] = text
    if not files:
        raise ValueError(f"no portable edits for the skill {skill!r}")
    return files
