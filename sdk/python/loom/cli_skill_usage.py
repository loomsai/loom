"""`loom skill usage <namespace>[/<name>]`: which revisions of a namespace's skills were
fetched from the server, and which skills are stale.

The command prints what `skill.usage` answers. Every sentence is the server's: the
statement of what the counts mean and what the report cannot see, then for each skill
its own statement. Under it come the numbers the sentences are built from, one line a
revision, and the stale codes. `--by-subject` adds who fetched each revision, which the
server answers to an administrator of the namespace and refuses to anyone else.

A count is a lower bound, and a fetch is a request for the skill's text: the command
never says what a session did with it.

Exit 0 when the report was printed, 2 when the server does not serve `skill.usage`.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from loom.cli_skill import _action, _ask, _caller_flags, _print_notes, _shown

USAGE_OP = "skill.usage"

_USAGE_HELP = """Report which revisions of a namespace's skills were fetched from the server,
and which skills are stale.

  loom skill usage team
  loom skill usage team/deploy-notes --days 90
  loom skill usage team --by-subject --json

A fetch is a request for a published revision's text that the server's request ledger
holds. Every count is a lower bound: the ledger can drop a row, and a copy pulled to a
folder is read without a fetch. A look from the dashboard, the assistant or
`loom skill show` is counted apart. The report lists the skills you can list in the
namespace; --by-subject names who fetched each revision and needs admin on it.

What the server did not apply or could not read is printed on standard error; with
--json it is in ignored_args and degraded.

Exit 0 when the report was printed, 2 when the server does not serve skill.usage.
"""

# How a fetch reached the server, in the words every surface uses.
_OVER = {"mcp": "over MCP", "http": "over HTTP (the command, an SDK or a job)"}
# Who made a read that carries no subject, as a server with sign-in off records it: the
# dashboard's words.
NO_SUBJECT = "no sign-in"


def add_parsers(actions: Any) -> None:
    usage = _action(actions, "usage", "report which revisions were fetched", _USAGE_HELP)
    usage.add_argument("skills", metavar="namespace[/name]", help="a namespace, or one skill of it")
    usage.add_argument(
        "--days", type=int, metavar="N", help="count fetches of the last N days, 1 to 90"
    )
    usage.add_argument(
        "--by-subject", action="store_true", help="name who fetched each revision (admin)"
    )
    _caller_flags(usage)


def _revision_line(entry: dict[str, Any]) -> str:
    """The numbers of one revision's sentence. `>=` marks a lower bound."""
    last = entry.get("last_at") or "never"
    return (
        f"  revision {entry.get('revision')}  sessions >= {entry.get('sessions', 0)}  "
        f"principals >= {entry.get('subjects', 0)}  last fetched {last}  "
        f"looks {entry.get('inspector_fetches', 0)}"
    )


def _subject_line(entry: dict[str, Any]) -> str:
    who = entry.get("subject") or NO_SUBJECT
    transport = str(entry.get("transport") or "")
    over = _OVER.get(transport, f"over {transport}")
    return (
        f"    {who} fetched revision {entry.get('revision')} between {entry.get('first_at')} "
        f"and {entry.get('last_at')}, {over}, as {entry.get('consumer')}"
    )


def render_usage(answer: dict[str, Any]) -> str:
    """The report as text: the server's statement, then each skill under its own."""
    parts = [_shown(answer.get("statement", ""))]
    for skill in answer.get("skills") or []:
        served = skill.get("published_revision")
        state = f"revision {served} is published" if served else "nothing is published"
        parts += ["", _shown(f"{skill.get('namespace')}/{skill.get('name')}  {state}")]
        parts.append(_shown(f"  {skill.get('statement', '')}"))
        parts += [_shown(_revision_line(entry)) for entry in skill.get("fetches") or []]
        if skill.get("stale"):
            parts.append(_shown(f"  stale: {', '.join(skill['stale'])}"))
        if skill.get("subjects"):
            parts.append("  who fetched:")
            parts += [_shown(_subject_line(entry)) for entry in skill["subjects"]]
    if not answer.get("skills"):
        parts += ["", "no skill to report"]
    return "\n".join(parts)


def usage(args: argparse.Namespace, server: str | None) -> int:
    namespace, _, name = args.skills.rpartition("/")
    if not namespace:
        namespace, name = name, ""
    fields: dict[str, Any] = {"name": name}
    if args.days is not None:
        fields["days"] = args.days
    if args.by_subject:
        fields["by_subject"] = True
    answer, _ = _ask(args, server, USAGE_OP, fields, namespace)
    if answer is None:
        return 2
    print(json.dumps(answer, indent=2) if args.json else render_usage(answer))
    _print_notes(args, answer)
    return 0
