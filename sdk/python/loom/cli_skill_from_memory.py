"""`loom skill save --from-memory <namespace>/<key>`: a draft built from memories.

The server builds the text: the command sends the memories named, the `--name` and the
`--description` to `skill.check` as `from_memories`, and the answer holds the
`SKILL.md`, one evidence entry a memory and the check of that text. The command writes
no text of its own and calls no model.

A memory the server will not build from (one this token does not read, one labelled
`high`, one filed under a user) is listed on standard error and the command exits 1
with nothing saved. A server that names `from_memories` in `ignored_args` checked an
empty folder instead: the command says so and exits 2, and saves nothing.

Without `--apply` the command prints the text, the evidence, the check and what a save
would replace (`render_plan`). With `--apply` it sends the text to `skill.save` as the
one file of the draft, with the evidence the server answered and then the `--evidence`
entries, and `source_class` `derived`: the text is built from stored rows.

`fault` refuses a malformed invocation before any request, with exit 2.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from loom import cli_output, cli_skill

# The field of `skill.check` that asks for a draft.
FIELD = "from_memories"
OWNED = (
    "The draft's text is a copy that {namespace} owns. Erasing a memory it was built from "
    "blocks the draft until it is saved again, and does not change the text."
)


def memory_refs(values: list[str]) -> list[dict[str, str]] | str:
    """The `--from-memory` values as the pairs `skill.check` takes, in order, or the
    sentence that says why they are not. A value is split at its first `/`: a namespace
    name holds none and a key may."""
    refs: list[dict[str, str]] = []
    for value in values:
        namespace, _, key = value.partition("/")
        if not namespace or not key:
            return "name a memory <namespace>/<key>"
        if values.count(value) > 1:
            return f"{value} is named twice"
        refs.append({"namespace": namespace, "key": key})
    return refs


def fault(args: argparse.Namespace) -> str:
    """Why this `save` cannot run as invoked; "" when it can. Read before any request."""
    labelled = args.name is not None or args.description is not None
    if not args.from_memory:
        if labelled:
            return "--name and --description go with --from-memory: a folder's are in its SKILL.md"
        return "" if args.dir else "give a skill folder, or --from-memory <namespace>/<key>"
    if args.dir:
        return "give a skill folder or --from-memory, not both"
    if args.name is None or args.description is None:
        return "--from-memory needs --name and --description: the draft's frontmatter"
    if args.source_repo or args.source_path or args.source_commit:
        return "--source-repo, --source-path and --source-commit go with a folder"
    if args.source_class:
        return "--source-class goes with a folder: a draft built from memories is saved as derived"
    refs = memory_refs(args.from_memory)
    if isinstance(refs, str):
        return refs
    if len(refs) + len(args.evidence) > cli_skill.EVIDENCE_MAX:
        return f"a draft cites at most {cli_skill.EVIDENCE_MAX} entries"
    return ""


def command(args: argparse.Namespace, replaced: dict[str, Any]) -> str:
    """The command that saves the draft this run planned: every flag given, each value
    quoted for a shell, then the session options the run was given. The exact text: a
    line feed of a value is in it."""
    parts = ["loom", "skill", "save"]
    for value in args.from_memory:
        parts += ["--from-memory", value]
    parts += ["--namespace", args.namespace, "--name", args.name]
    parts += ["--description", args.description]
    if args.note:
        parts += ["--note", args.note]
    for value in args.evidence:
        parts += ["--evidence", value]
    parts.append("--apply")
    if replaced:
        parts += ["--expected-revision", str(replaced["revision"])]
    return cli_output.shell_command(parts, cli_output.session_words(args))


def draft_lines(args: argparse.Namespace, answer: dict[str, Any]) -> list[str]:
    """The text the server built and the entries a save of it would cite."""
    refs = memory_refs(args.from_memory)
    assert not isinstance(refs, str)  # `fault` refused a malformed value
    count = "1 memory" if len(refs) == 1 else f"{len(refs)} memories"
    lines = [f"SKILL.md, built from {count}:", cli_skill._text(answer.get("draft")), "evidence:"]
    for ref, entry in zip(refs, answer.get("evidence") or [], strict=True):
        cited = f"  memory {entry.get('namespace')} {entry.get('id')}  ({ref['key']})"
        lines.append(cli_skill._shown(cited))
    return [*lines, *(cli_skill._shown(f"  {value}") for value in args.evidence)]


def render_plan(args: argparse.Namespace, replaced: dict[str, Any], dropped: str) -> str:
    """What a save of the draft would do, and the command that does it. `dropped` is
    the line of `cli_skill.evidence_drop_line`."""
    lines = cli_skill.replaces_lines(replaced)
    if dropped:
        lines.append(dropped)
    lines.append(OWNED.format(namespace=args.namespace))
    lines.append("nothing was saved. To save this draft:")
    # A line feed and a tab of a quoted value stay as they are: a shell would send the
    # escape printed in their place.
    run = cli_skill._shown(command(args, replaced), keep="\t\n")
    return "\n".join(cli_skill._shown(line) for line in lines) + f"\n  {run}"


def _built(args: argparse.Namespace, server: str | None) -> tuple[dict[str, Any], str] | int:
    """The answer of the server's render and the serving build; or the exit code, with
    the reason on standard error, when no draft was built."""
    refs = memory_refs(args.from_memory)
    fields = {"files": [], FIELD: refs, "name": args.name, "description": args.description}
    answer, build = cli_skill._ask(args, server, cli_skill.OP, fields, args.namespace)
    if answer is None:
        return 2
    if FIELD in (answer.get("ignored_args") or []):
        # A server without the field checked the empty folder: its answer is no draft.
        print("loom skill save: this server does not render drafts yet", file=sys.stderr)
        return 2
    if not answer.get("draft"):
        for note in answer.get("refusals") or []:
            print(cli_skill._shown(note.get("message")), file=sys.stderr)
        print("loom skill save: no draft was built; nothing was saved", file=sys.stderr)
        return 1
    return answer, build


def _plan(
    args: argparse.Namespace,
    server: str | None,
    answer: dict[str, Any],
    build: str,
    evidence: list[dict[str, str]],
) -> int:
    """`save --from-memory` without `--apply`: reads only."""
    replaced: dict[str, Any] = {}
    dropped = ""
    if answer.get("ok"):
        held = cli_skill.replaced_plan(args, server, str(answer.get("name") or ""), evidence)
        if held is None:
            return 2
        replaced, dropped = held
    if args.json:
        check = {k: v for k, v in answer.items() if k not in ("draft", "evidence")}
        plan = {"text": answer["draft"], "evidence": evidence, "check": check}
        print(json.dumps({**plan, "replaces": replaced or None}, indent=2))
        return 0 if answer.get("ok") else 1
    print("\n".join(draft_lines(args, answer)))
    print(cli_skill.render(answer, [], build))
    if answer.get("ok"):
        print(render_plan(args, replaced, dropped))
    cli_skill._print_notes(args, answer)
    return 0 if answer.get("ok") else 1


def save(args: argparse.Namespace, server: str | None) -> int:
    """Run `loom skill save --from-memory`, after `fault` passed the invocation."""
    given = cli_skill.evidence_entries(args.evidence)
    if isinstance(given, str):
        print(f"loom skill save: {given}; nothing was sent", file=sys.stderr)
        return 2
    built = _built(args, server)
    if isinstance(built, int):
        return built
    answer, build = built
    evidence = [*(answer.get("evidence") or []), *given]
    if not args.apply:
        return _plan(args, server, answer, build, evidence)
    # The number the caller gave, never one read here: a save replaces only a revision
    # its writer has seen.
    expected = args.expected_revision or 0
    fields: dict[str, Any] = {
        "files": [{"path": "SKILL.md", "text": answer["draft"]}],
        "expected_revision": expected,
        "evidence": evidence,
        # The text is built from stored rows, not written by the caller.
        "source_class": "derived",
    }
    if args.note:
        fields["note"] = args.note
    return cli_skill.send_save(args, server, fields, expected)
