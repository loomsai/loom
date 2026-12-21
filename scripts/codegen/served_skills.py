"""Generate the skills Loom's MCP server serves from the Claude Code plugin's skill files.

The plugin's skills (`integrations/claude-code-plugin/skills/`) are the one source.
A served skill is the plugin's file with the text that only holds beside the plugin's
hooks taken out: `SERVED` names, per file, the sections dropped by heading and the
passages replaced. Everything else is the plugin's bytes, so a served skill cannot
drift from the plugin's:

  - an edit to the plugin's file that touches a named passage or heading fails here
    until `SERVED` is brought up to date;
  - text that names a hook, the plugin, a slash command, a client environment variable,
    a skill that is not served, or `!` command and `@` file syntax fails `_plugin_only`,
    so a sentence added to the plugin's file reaches a served skill only if a client
    without the plugin can follow it.

The frontmatter is written as `name` and a one-line quoted `description`, so every YAML
reader gets the string the manifest carries. `manifest.json` holds each file's SHA-256
digest and byte size: the server answers `skills/list` from it without hashing.

    python scripts/codegen/served_skills.py           # write
    python scripts/codegen/served_skills.py --check   # exit 1 when a file is stale (CI)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.codegen.common import GeneratedFile  # noqa: E402

# The package limits, which are also what the one client documented to load served
# skills accepts: larger files or skills do not load there.
from server.identity.domain.skill_format import FILE_BYTES_MAX, SKILL_BYTES_MAX  # noqa: E402

SOURCE = ROOT / "integrations" / "claude-code-plugin" / "skills"
TARGET = ROOT / "server" / "transport" / "served_skills"
MANIFEST = "manifest.json"
COMMAND = "python scripts/codegen/served_skills.py"

# A client puts every served skill's name and description in every request.
LISTING_CHARS_MAX = 700


@dataclass(frozen=True)
class Served:
    """How one plugin skill file becomes the served one."""

    # Headings whose section (to the next heading of that level or above) is left out.
    drop_sections: tuple[str, ...] = ()
    # (the plugin's passage, the served one): each must occur exactly once.
    replace: tuple[tuple[str, str], ...] = ()


SERVED: dict[str, dict[str, Served]] = {
    "loom-memory": {
        "SKILL.md": Served(
            replace=(
                (  # the section it points to is not served: the plugin's hooks name the namespace
                    '- A rule the user states for everyone about a file: "Team file rules" in\n'
                    "  `reference.md`.\n",
                    "",
                ),
                (
                    "The plugin's hooks already capture every turn of the session: never write\n"
                    "the conversation yourself. This skill is",
                    "This skill is",
                ),
                (
                    "with nothing\nto read first; a Loom defect is `improve-loom-for-my-repo`.",
                    "with nothing\nto read first.",
                ),
                (  # `loom_decision_record` is a tool only in the coding listing
                    "(`decision.record` is the tool\n`loom_decision_record`)",
                    "(`memory.set` is the tool\n`loom_memory_set`)",
                ),
                (  # no session start names the trunk or, under Codex, the run
                    "trunk code namespace (the session\n"
                    "start names it, else `primary_namespace` on its `code.repos` entry); if that\n"
                    "write is refused for your role (`AUTH_INSUFFICIENT`), record it again "
                    "without\n`namespace`, in this session's. Name `run_id` only when the session "
                    "start gives\nyou one.\n",
                    "trunk code namespace\n"
                    "(`primary_namespace` on its `code.repos` entry); if that write is refused "
                    "for\nyour role (`AUTH_INSUFFICIENT`), record it again without `namespace`, "
                    "in this\nsession's. Name `run_id` only for a run your `run.begin` returned.\n",
                ),
                (
                    "the primer's `<namespace_guide>`",
                    "`context.pack`'s `<namespace_guide>`",
                ),
                (  # no capture runs for an MCP client: only a pin decides
                    "The user decides it\n  by saying so, which the session's capture adopts, or"
                    " by pinning it.",
                    "The user decides it\n  by pinning it.",
                ),
                (  # capture review and suggestions are reviewed through the plugin's script
                    '- Memories and suggestions waiting for review: "Review" in reference.md.\n',
                    "",
                ),
                (
                    "at task end, to review or hold memories.",
                    "and at task end.",
                ),
                (  # the `loom:` switches are read by the plugin's prompt hook
                    "If the user asks you not to remember something or not to use memory, give\n"
                    "them the switches to type: `loom: off-record` keeps the rest of the session\n"
                    "out of Loom (`loom: on-record` resumes); `loom: no-recall` skips memory for\n"
                    "one prompt. You cannot switch it yourself; it is off only when a line\n"
                    'starting "Loom: off the record" says so.\n\n',
                    "",
                ),
            ),
        ),
        "reference.md": Served(
            drop_sections=("## Team file rules", "## Review: memories waiting for review"),
            replace=(
                (
                    "run `namespace.audit` and the\n"
                    "`loom-optimize` skill — it plans the rework, waits for the owner, and keeps\n"
                    "every old key readable through a redirect. You do not have to go looking\n"
                    "in a session whose token reads the whole namespace:\n"
                    "when the namespace is being used as an object store, `context.pack` carries\n"
                    "a `namespace_health` block at session start and the plugin's Stop hook\n"
                    "(`loom-namespace-health`) hands you one line at session end\n"
                    "naming the critical codes (a session narrowed to one user or session gets\n"
                    "neither) — both point at `/loom-optimize`.",
                    "run `namespace.audit`. You do not have to go looking:\n"
                    "when the namespace is being used as an object store, a `context.pack` that\n"
                    "reads the whole namespace carries a `namespace_health` block; one narrowed\n"
                    "to one user or session carries none.",
                ),
                (" The plugin's `LOOM_PROJECT_SCOPE=tag` mode relies on this.", ""),
                (
                    "The plugin's Stop hook (`loom-validate-gate`) runs that call\n"
                    "for you, scoped to the keys this session wrote, and blocks your first stop\n"
                    "with any error or warning finding that names them — read the block as a\n"
                    "compiler error: fix the named key (same key, `memory.set`; a conflict "
                    "between two rows is\n"
                    "settled by the namespace's owner: in a namespace you own or administer, call\n"
                    "`conflicts.resolve`; in any other, or where the call is refused "
                    "(`OP_NOT_ON_MCP` from a\n"
                    "server that does not serve it over MCP), leave it to the owner's Review "
                    "queue in the\n"
                    "dashboard), or say in your report why you left it. The second stop\n"
                    "passes; `info` findings never block. A sibling hook "
                    "(`loom-namespace-health`) audits the namespace's usage once per session "
                    "and blocks\n"
                    "the first stop with one line only when a finding is critical (never in a\n"
                    "session narrowed to one user or session, whose audit is refused); it is not\n"
                    "about your keys but about how the namespace is being used — answer it by\n"
                    "running `/loom-optimize`, not by rewriting rows by hand.\n\n",
                    "Fix the key a finding names (same key, `memory.set`; a conflict between "
                    "two rows is\n"
                    "settled by the namespace's owner: in a namespace you own or administer, call\n"
                    "`conflicts.resolve`; in any other, or where the call is refused "
                    "(`OP_NOT_ON_MCP` from a\n"
                    "server that does not serve it over MCP), leave it to the owner's Review "
                    "queue in the\n"
                    "dashboard), or say in your report why you left it.\n\n",
                ),
                (
                    "the primer's `<namespace_guide>`\nsection)",
                    "`context.pack`'s `<namespace_guide>`\nsection)",
                ),
            ),
        ),
    },
    "loom-code": {
        "SKILL.md": Served(
            replace=(
                (" NOT for LOCAL-FIRST sessions.", ""),
                (
                    "If the startup primer says LOCAL-FIRST, use local grep/Read; the code guard\n"
                    "stands down. Use Loom only when asked about upstream, naming the indexed "
                    "commit.\n\n",
                    "",
                ),
                (
                    " Follow this routing even\n"
                    "without hooks. A hook may supply evidence or redirect a local lookup; "
                    "reuse that\n"
                    "evidence when it answers the question.\n\n"
                    "If a hook or the current prompt",
                    "\n\nIf the current prompt",
                ),
                (
                    "when the\n  session primer says your checkout is behind, report them",
                    "when your\n  checkout is at another commit, report them",
                ),
                (
                    "(Claude Code needs no `run_id`; under Codex pass the run id from the "
                    "session's context)",
                    "(pass `run_id`: the id your `run.begin` returned)",
                ),
            ),
        ),
        "reference.md": Served(
            replace=(
                (
                    "\n> When this plugin is installed, the `loom-code-shunt` PreToolUse hook "
                    "answers\n"
                    "> two kinds of call from the index inside an indexed repo by default: a "
                    "whole-file read\n"
                    "> of a file over 800 lines (`Read`, or `cat`, `bat`, `less`, `more`, `nl` "
                    "or `tac` in\n"
                    "> the shell) is refused with the file's declarations, and a one-file grep "
                    "for a symbol\n"
                    "> (`Grep`, or `grep` in the shell) with its definition, once per symbol "
                    "per session.\n"
                    "> It answers only for files unchanged since the indexed commit: files "
                    "your checkout\n"
                    "> changed, targeted reads (`head`, `tail`, `sed -n` slices), tree-wide "
                    "greps, shell\n"
                    "> commands of several parts and anything the index does not answer in "
                    "full run. The\n"
                    "> refusal is the result, not an error; the identical call again runs. "
                    "With\n"
                    "> `LOOM_SHUNT_READ_CAP` set, a ranged read longer than the cap is refused "
                    "with the\n"
                    "> declarations in its span, at most twice per file per session. A\n"
                    "> `loom_code_rename_plan` call runs with the files your checkout changed "
                    "since the\n"
                    "> indexed commit added to its `changed_paths`, so the plan leaves them "
                    "alone.\n"
                    "> `LOOM_CODE_SHUNT=off` or `git config loom.codeShunt off` turns it off.\n\n",
                    "",
                ),
                (" The code hook answers\n  only for files unchanged since `as_of`.", ""),
                (
                    " (the code hook adds the files your checkout changed as `changed_paths`)",
                    ", and the files your checkout changed as `changed_paths`",
                ),
            ),
        ),
    },
}

# What a client without the plugin cannot follow, and what a host does not run in a
# served skill.
_PLUGIN_ONLY: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"hook", re.IGNORECASE), "a hook"),
    (re.compile(r"plugin", re.IGNORECASE), "the plugin"),
    (re.compile(r"LOCAL-FIRST"), "the plugin's local-first mode"),
    (re.compile(r"/clickhouse-loom:|/loom[-:]"), "a slash command"),
    (re.compile(r"\b(?:LOOM|CLAUDE)_[A-Z]"), "a client environment variable"),
    (re.compile(r"!`"), "a `!` command"),
    (re.compile(r"(?<![\w`<])@[\w./~]"), "an `@` file reference"),
)


class ServedSkillError(ValueError):
    """A plugin skill file that cannot become the served one as `SERVED` says."""


def _drop_section(text: str, heading: str, where: str) -> str:
    lines = text.split("\n")
    starts = [i for i, line in enumerate(lines) if line == heading]
    if len(starts) != 1:
        raise ServedSkillError(f"{where}: heading {heading!r} occurs {len(starts)} times, not once")
    level = len(heading) - len(heading.lstrip("#"))
    closes = re.compile(rf"#{{1,{level}}} ")
    end = next((i for i in range(starts[0] + 1, len(lines)) if closes.match(lines[i])), len(lines))
    return "\n".join(lines[: starts[0]] + lines[end:])


def _plugin_only(text: str, unserved: tuple[str, ...], where: str) -> None:
    """Raise when ``text`` names something only the plugin provides."""
    found = [what for pattern, what in _PLUGIN_ONLY if pattern.search(text)]
    found += [f"the skill `{name}`, which is not served" for name in unserved if name in text]
    if found:
        raise ServedSkillError(
            f"{where} names {'; '.join(found)}: drop or replace that text in SERVED"
        )


def transform(text: str, spec: Served, *, unserved: tuple[str, ...] = (), where: str = "") -> str:
    """The plugin's file ``text`` as it is served."""
    for old, new in spec.replace:
        if text.count(old) != 1:
            raise ServedSkillError(
                f"{where}: the passage {old[:60]!r} occurs {text.count(old)} times, not once"
            )
        text = text.replace(old, new)
    for heading in spec.drop_sections:
        text = _drop_section(text, heading, where)
    _plugin_only(text, unserved, where)
    return text


def skill_md(text: str, name: str, where: str = "") -> tuple[str, dict[str, str]]:
    """A served `SKILL.md` and its frontmatter: ``text`` with the frontmatter written as
    `name` and a one-line quoted `description`."""
    opened, _, rest = text.partition("---\n")
    front, closed, body = rest.partition("\n---\n")
    if opened or not closed:
        raise ServedSkillError(f"{where}: no frontmatter")
    fields = yaml.safe_load(front)
    if set(fields) != {"name", "description"} or fields["name"] != name:
        raise ServedSkillError(
            f"{where}: a served skill's frontmatter is `name` (its directory, {name!r}) and "
            f"`description`; this one has {sorted(fields)}"
        )
    frontmatter = {"name": name, "description": " ".join(str(fields["description"]).split())}
    described = json.dumps(frontmatter["description"], ensure_ascii=False)
    return f"---\nname: {name}\ndescription: {described}\n---\n{body}", frontmatter


def check_sizes(skills: list[dict[str, Any]], files: dict[str, bytes]) -> None:
    """Raise when a file, a skill or the listing is larger than a client accepts."""
    listing = 0
    for skill in skills:
        name = skill["frontmatter"]["name"]
        sizes = {path: len(data) for path, data in files.items() if path.startswith(f"{name}/")}
        for path, size in sizes.items():
            if size > FILE_BYTES_MAX:
                raise ServedSkillError(
                    f"{path} is {size} bytes; a file is at most {FILE_BYTES_MAX}"
                )
        if sum(sizes.values()) > SKILL_BYTES_MAX:
            raise ServedSkillError(
                f"{name} is {sum(sizes.values())} bytes; a skill is at most {SKILL_BYTES_MAX}"
            )
        listing += len(name) + len(skill["frontmatter"]["description"])
    if listing > LISTING_CHARS_MAX:
        raise ServedSkillError(
            f"the served names and descriptions are {listing} characters; every request of a "
            f"client carries them, so they are at most {LISTING_CHARS_MAX}"
        )


def build(source: Path = SOURCE) -> dict[str, bytes]:
    """Every generated file's bytes by its path under `TARGET`, the manifest included."""
    unserved = tuple(
        sorted(d.name for d in source.iterdir() if d.is_dir() and d.name not in SERVED)
    )
    files: dict[str, bytes] = {}
    skills: list[dict[str, Any]] = []
    for name, specs in SERVED.items():
        frontmatter: dict[str, str] = {}
        for filename, spec in specs.items():
            where = f"{name}/{filename}"
            text = (source / name / filename).read_text(encoding="utf-8")
            text = transform(text, spec, unserved=unserved, where=where)
            if filename == "SKILL.md":
                text, frontmatter = skill_md(text, name, where)
            files[where] = text.encode("utf-8")
        skills.append(
            {
                "frontmatter": frontmatter,
                "files": [
                    {
                        "path": filename,
                        "digest": "sha256:"
                        + hashlib.sha256(files[f"{name}/{filename}"]).hexdigest(),
                        "size": len(files[f"{name}/{filename}"]),
                    }
                    for filename in specs
                ],
            }
        )
    check_sizes(skills, files)
    manifest = json.dumps({"skills": skills}, indent=2, ensure_ascii=False) + "\n"
    files[MANIFEST] = manifest.encode("utf-8")
    return files


def sync(*, check: bool, target: Path = TARGET) -> int:
    """Write or check every generated file; 1 when one is stale or has no source."""
    files = build()
    stale = 0
    for path, data in files.items():
        stale += GeneratedFile(target / path, COMMAND).sync(data.decode("utf-8"), check=check)
    for orphan in sorted(p for p in target.rglob("*") if p.is_file()):
        if orphan.relative_to(target).as_posix() in files:
            continue
        if check:
            shown = GeneratedFile(orphan, COMMAND).display
            print(f"orphan (no source): {shown}: run {COMMAND}", file=sys.stderr)
            stale += 1
        else:
            orphan.unlink()
    return 1 if stale else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 when a served file is stale")
    args = ap.parse_args(argv)
    try:
        return sync(check=args.check)
    except ServedSkillError as e:
        print(f"served skills: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
