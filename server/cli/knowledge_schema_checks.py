"""`loom knowledge schema-checks list|run|show|set|detach`: a namespace's schema checks
over a running server's `knowledge.schema_checks.*` ops, as the token's principal.
`run --all` reads the list once and runs each listed target, one call at a time in the
list's order, and the command exits with the code of the worst outcome, so a scheduler
runs one line. `show` prints one target's check and a page of its results. `set` writes
a definition from a file: it reads the hash of the target's content through `memory.get`
or `knowledge.get`, binds the definition to it, and prints what the file changes in the
attached check; `detach` ends a check. Both are a dry run until `--apply`. The server
holds every rule: the command skips, sorts and filters nothing of the list, and of a
definition it refuses only a file that is no declaration and content with no hash to
bind. It keeps nothing between two invocations. Each command ends with, on standard
error, the fields the server did not apply and what its answers are missing (`_noted`)."""

from __future__ import annotations

import argparse
import functools
import json
import re
import sys
import time
from collections.abc import Callable
from typing import Any

from server.cli._apply import add_apply_flags
from server.cli._client import detail_line, not_signed_in, post_op, print_notes
from server.cli.knowledge_source import _common, _json_file, _phrase, _principal
from server.tracker.domain.contract import unwrap

_LIST = "knowledge.schema_checks.list"
_RUN = "knowledge.schema_checks.run"
_GET = "knowledge.schema_checks.get"
_SET = "knowledge.schema_checks.set"
_MEMORY_GET = "memory.get"
_DOCUMENT_GET = "knowledge.get"

# The run op's client timeout (`client_timeout_s`). A test holds the two equal:
# importing the op here would load its handlers.
RUN_TIMEOUT_S = 135  # not a setting: the op declares it
# The seconds one command sleeps on refusals in total. A wait that does not fit in what
# is left is not taken, so a refusal every target meets costs this once, not once a target.
WAIT_BUDGET_S = 120  # not a setting: a bound on one command's own sleeps, not on serving

# The exit code of each word a target's line starts with; the command exits with the
# highest any target gave. 2 is a wrong command line and is given before any request.
_EXIT_STOPPED = 1
_EXIT = {"passed": 0, "unable": 3, "not_run": 4, "drift": 5}
# A refusal about the one target: the loop reports it and goes on.
_TARGET_REFUSALS = (409, 422)
# A refusal that names a wait in `detail.retry_after_s`.
_WAIT_STATUSES = (429, 503)

# The kinds `set` has a content read for.
_BOUND_KINDS = ("memory", "document")
# The fields that name a declared column.
_NAME_FIELDS = ("database", "table", "column")
# What `memory.get` is asked for: the hash, and the identity of the row that answered.
_MEMORY_FIELDS = ("content_sha256", "agent", "user_id", "session_id")
# The form of `if_match_sha256`.
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CONTENT_CHANGED = (
    "The content changed while the command ran. Nothing was saved. Run the command again."
)

_sleep = time.sleep

_EXIT_CODES = (
    "Exit codes, the highest any check gave: 0 every check passed, or none is attached; "
    "1 the command stopped before the end; 2 a wrong command line or no token; 3 a check "
    "answered unable; 4 a check was not run; 5 a check answered drift."
)


def register_knowledge_schema_checks_cli(ksub: Any) -> None:
    p = ksub.add_parser("schema-checks", help="A namespace's schema checks, over a running server.")
    csub = p.add_subparsers(dest="schema_checks_command", required=True)
    p_list = csub.add_parser(
        "list",
        help="Print every schema check attached in the namespace with its state, then "
        "the count of each state (knowledge.schema_checks.list).",
    )
    _common(p_list, "The namespace whose schema checks are listed")
    p_list.add_argument(
        "--state",
        action="append",
        default=[],
        help="Only checks in this state, such as drift or never_run; repeatable",
    )
    p_list.set_defaults(func=_noted(_cmd_list))
    run_help = (
        "Run one target's schema check against its source, or with --all every "
        "check the namespace lists, one at a time (knowledge.schema_checks.run). " + _EXIT_CODES
    )
    # The description puts the exit codes on the command's own help page.
    p_run = csub.add_parser("run", help=run_help, description=run_help)
    _common(p_run, "The namespace whose schema checks are run")
    p_run.add_argument(
        "target_key",
        nargs="?",
        default=None,
        help="The memory key or the document's source_uri; needs --kind",
    )
    p_run.add_argument("--kind", default=None, help="The target's kind, such as memory or document")
    p_run.add_argument(
        "--agent", default=None, help="The agent of a memory target, as list prints it"
    )
    p_run.add_argument(
        "--all", action="store_true", help="Run every check the namespace lists, in its order"
    )
    p_run.set_defaults(func=_noted(_cmd_run))
    _register_show(csub)
    _register_set(csub)
    _register_detach(csub)


def _target_arguments(p: argparse.ArgumentParser) -> None:
    """One target, as `run` spells it."""
    p.add_argument("target_key", help="The memory key or the document's source_uri")
    p.add_argument("--kind", required=True, help="The target's kind: memory or document")
    p.add_argument("--agent", default=None, help="The agent of a memory target, as list prints it")


def _register_show(csub: Any) -> None:
    text = (
        "Print one target's schema check: its state, who declared it and when, the "
        "declared columns and a page of its results, newest first, each with its id and "
        "findings (knowledge.schema_checks.get). With --json the answer prints whole."
    )
    p = csub.add_parser("show", help=text, description=text)
    _common(p, "The namespace that holds the target")
    _target_arguments(p)
    p.add_argument(
        "--before",
        metavar="TIME",
        default=None,
        help="Only results checked before this time: the time the `older` line of the "
        "page before prints",
    )
    p.add_argument(
        "--limit",
        type=int,
        metavar="N",
        default=None,
        help="The results in one page, 1 to 100 (default: 20)",
    )
    p.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p.set_defaults(func=_noted(_cmd_show))


def _register_set(csub: Any) -> None:
    text = (
        "Attach a schema check to a shared memory or a document, or replace the one "
        "attached (knowledge.schema_checks.set, namespace admin). The command reads the "
        "hash of the content as it is now (memory.get or knowledge.get) and binds the "
        "check to it. Without --apply it is a dry run: it prints what the declaration "
        "adds, removes and changes and writes nothing; the server checks the declaration "
        "only when it is written."
    )
    p = csub.add_parser("set", help=text, description=text)
    _common(p, "The namespace that holds the target")
    _target_arguments(p)
    p.add_argument(
        "--from",
        dest="from_file",
        required=True,
        metavar="FILE",
        help="A JSON file that holds `source`, the name of a source registered for the "
        "namespace, and `objects`, a list of {database, table, column, type}; the answer "
        "of `show --json` is read too; - reads standard input",
    )
    add_apply_flags(p, writes="attach the check")
    p.set_defaults(func=_noted(_cmd_set))


def _register_detach(csub: Any) -> None:
    text = (
        "Detach the schema check of one target (knowledge.schema_checks.set with no "
        "objects, namespace admin). Results already recorded are kept. Without --apply it "
        "is a dry run: it prints the check and writes nothing."
    )
    p = csub.add_parser("detach", help=text, description=text)
    _common(p, "The namespace that holds the target")
    _target_arguments(p)
    add_apply_flags(p, writes="detach the check")
    p.set_defaults(func=_noted(_cmd_detach))


def _line(text: object) -> str:
    """`text` on one terminal line: a key and a live type are another party's text, so
    a line break or a control character in one is shown escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def _say(*fields: object, indent: str = "") -> None:
    """One tab-separated line on stdout, flushed so a scheduler's log follows the loop."""
    print(indent + "\t".join(_line(f) for f in fields), flush=True)


def _named_wait(status: int, out: dict[str, Any]) -> int | None:
    """The seconds a refusal names, at least 1; None for an answer that names none. It
    reads the status and the field, never the code: 503 has more than one code."""
    detail = out.get("detail")
    if status not in _WAIT_STATUSES or not isinstance(detail, dict):
        return None
    seconds = detail.get("retry_after_s")
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        return None
    return max(1, seconds)


def _failure(op: str, status: int, out: dict[str, Any]) -> str:
    """`<op> → <what was answered>` for an answer that is not a 200."""
    if status == 0:
        return f"{op} → no Loom answer: {_line(out.get('detail', ''))}"
    # A refusal's message can quote the key it was sent.
    return f"{op} → {_line(_refusal(status, out))}"


def _refusal(status: int, out: dict[str, Any]) -> str:
    detail = out.get("detail")
    # A string detail is another server's page (a proxy's), never printed.
    return detail_line(status, _phrase(status), None if isinstance(detail, str) else detail)


class _Calls:
    """One command's calls: its server, its principal, the seconds it may still wait and
    `answered`, the list that keeps each answer of status 200, in order."""

    def __init__(
        self, args: argparse.Namespace, token: str, org: str, answered: list[dict[str, Any]]
    ) -> None:
        self._url = args.server_url
        self._token = token
        self._not_signed_in = not_signed_in(args)
        self._scope = {"org": org, "namespace": args.namespace}
        self._wait_left_s = WAIT_BUDGET_S
        self._answered = answered

    def send(
        self, op: str, body: dict[str, Any], timeout: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        """Send `op`. A refusal that names a wait that fits in the budget is waited out
        and the call sent once more; the second answer stands. A 401 to a call sent
        without a token prints `not_signed_in`, ahead of the caller's refusal line. The
        answer returned is kept when its status is 200."""
        request = {**self._scope, **body}
        status, out = self._post(op, request, timeout)
        if status == 401 and not self._token:
            print(self._not_signed_in, file=sys.stderr)
        wait_s = _named_wait(status, out)
        if wait_s is not None and wait_s <= self._wait_left_s:
            self._wait_left_s -= wait_s
            _sleep(wait_s)
            status, out = self._post(op, request, timeout)
        if status == 200:
            self._answered.append(out)
        return status, out

    def _post(
        self, op: str, request: dict[str, Any], timeout: float | None
    ) -> tuple[int, dict[str, Any]]:
        # Only `run` passes a timeout; `list` keeps `post_op`'s.
        if timeout is None:
            return post_op(self._url, op, request, self._token)
        return post_op(self._url, op, request, self._token, timeout)

    def listed(self, states: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        """The list's items and counts as served, or None once the failure is printed."""
        status, out = self.send(_LIST, {"state": states} if states else {})
        items = out.get("items")
        if status == 200 and isinstance(items, list) and all(isinstance(i, dict) for i in items):
            counts = out.get("counts")
            return items, counts if isinstance(counts, dict) else {}
        if status == 200:
            # A 200 whose `items` is not a list of objects is not the op's answer.
            status, out = 0, {"detail": "the answer holds no list of checks"}
        print(_failure(_LIST, status, out), file=sys.stderr)
        return None

    def check(self, body: dict[str, Any]) -> dict[str, Any] | None:
        """The answer of `knowledge.schema_checks.get` for the target in `body`, or None
        once the failure is printed."""
        status, out = self.send(_GET, body)
        found = out.get("found")
        holds_check = isinstance(out.get("item"), dict)
        if status == 200 and isinstance(found, bool) and (holds_check or not found):
            return out
        _say_failure(_GET, status, out)
        return None

    def written(self, body: dict[str, Any], attaches: bool) -> dict[str, Any] | None:
        """The answer of `knowledge.schema_checks.set`, or None once the failure is
        printed. An attach answers the check it stored; a detach answers none."""
        status, out = self.send(_SET, body)
        holds_check = isinstance(out.get("item"), dict)
        if status == 200 and isinstance(out.get("changed"), bool) and (holds_check or not attaches):
            return out
        _say_failure(_SET, status, out)
        detail = out.get("detail")
        code = detail.get("code") if isinstance(detail, dict) else None
        # The handler's one 409 of this code: the hash sent is not the content's now. The
        # hash the refusal carries is never sent in its place.
        if attaches and status == 409 and code == "PRECONDITION_FAILED":
            print(_CONTENT_CHANGED, file=sys.stderr)
        return None


def _say_failure(op: str, status: int, out: dict[str, Any]) -> None:
    """Print why `op` gave no check to read: its refusal, or a 200 that is not its answer."""
    if status == 200:
        status, out = 0, {"detail": "the answer holds no check"}
    print(_failure(op, status, out), file=sys.stderr)


def _calls(args: argparse.Namespace, answered: list[dict[str, Any]]) -> _Calls | None:
    principal = _principal(args)
    return None if principal is None else _Calls(args, *principal, answered)


def _noted(
    command: Callable[[argparse.Namespace, list[dict[str, Any]]], int],
) -> Callable[[argparse.Namespace], int]:
    """`command` as a parser's `func`, under the command's own name. It runs `command`
    with the list its calls keep their answers in, then prints on standard error, after
    the command's last line and whatever its exit code, the fields the server did not
    apply and what those answers are missing (`print_notes`): none under `--json`, which
    prints the answer itself."""

    @functools.wraps(command)
    def noted(args: argparse.Namespace) -> int:
        answered: list[dict[str, Any]] = []
        code = command(args, answered)
        if not getattr(args, "json", False):
            print_notes(*answered)
        return code

    return noted


def _cmd_list(args: argparse.Namespace, answered: list[dict[str, Any]]) -> int:
    calls = _calls(args, answered)
    if calls is None:
        return 2
    answer = calls.listed(args.state)
    if answer is None:
        return _EXIT_STOPPED
    items, counts = answer
    for item in items:
        _check_line(item)
    by_state = counts.get("by_state") or {}
    _say(f"total {counts.get('total', '')}", *(f"{s} {n}" for s, n in by_state.items()))
    return 0


def _check_line(item: dict[str, Any]) -> None:
    """Print one check: its state, its target, its source and when it last ran."""
    last = item.get("last_result")
    _say(
        item.get("state", ""),
        item.get("target_kind", ""),
        item.get("target_key", ""),
        item.get("agent", ""),
        item.get("source", ""),
        (last.get("checked_at") if isinstance(last, dict) else None) or "-",
    )


def _objects(served: object) -> list[dict[str, Any]]:
    """The objects of a served list: a value that is no list is an empty one, and an
    entry that is no object is skipped."""
    return [o for o in served if isinstance(o, dict)] if isinstance(served, list) else []


def _name(column: dict[str, Any]) -> tuple[str, ...]:
    """A column's database, table and column: what a declaration is sorted by."""
    return tuple(str(column.get(f, "")) for f in _NAME_FIELDS)


def _detail(result: dict[str, Any]) -> object:
    """The detail of a result's line: the count of objects as declared, the reason or the
    number of findings; '' for an outcome this build does not know."""
    outcome = result.get("outcome")
    if outcome == "passed":
        return result.get("ok_count", "")
    if outcome == "unable":
        return result.get("reason") or ""
    if outcome == "drift":
        findings = result.get("findings")
        return len(findings) if isinstance(findings, list) else 0
    return ""


def _say_findings(result: dict[str, Any], indent: str) -> None:
    """One line a finding: the finding, the column, the declared type and the live type."""
    for f in _objects(result.get("findings")):
        _say(
            f.get("finding", ""),
            ".".join(_name(f)),
            f.get("expected", ""),
            f.get("live_type", ""),
            indent=indent,
        )


def _wrong_run(args: argparse.Namespace) -> str:
    """Why `run`'s flags do not name one target or every target; '' when they do."""
    if (args.target_key is None) != args.all:
        return "give a target key with --kind, or --all, and not both"
    if args.all and (args.kind is not None or args.agent is not None):
        return "--all runs every listed check: it takes no --kind and no --agent"
    if not args.all and args.kind is None:
        return "a target key needs --kind, such as --kind memory"
    return ""


def _run_target(calls: _Calls, target: dict[str, Any]) -> tuple[str, str]:
    """Run one target and print its line. The word the line starts with, and '' or, for
    an answer that is not about this target, what was answered: nothing is printed for
    it and the loop stops."""
    status, out = calls.send(_RUN, target, RUN_TIMEOUT_S)
    address = (target["target_kind"], target["target_key"], target.get("agent", "-"))
    about_target = status in _TARGET_REFUSALS or _named_wait(status, out) is not None
    if status != 200 and not about_target:
        return "", _failure(_RUN, status, out)
    if status != 200:
        _say("not_run", *address, _refusal(status, out))
        return "not_run", ""
    result = out.get("result")
    result = result if isinstance(result, dict) else {}
    outcome = result.get("outcome")
    if outcome not in ("passed", "unable", "drift"):
        # An outcome this build does not know is printed as served and never passes.
        _say("not_run", *address, "" if outcome is None else outcome)
        return "not_run", ""
    # The id a report cites the result by.
    _say(outcome, *address, _detail(result), result.get("result_id") or "")
    if outcome != "passed":
        _say_findings(result, "  ")
    return str(outcome), ""


def _stopped(failure: str, target: dict[str, Any], later: int | None = None) -> None:
    """Print the answer that stopped the command, the target it stopped at and, for a
    loop, how many targets after it were never called."""
    kind, key = _line(target["target_kind"]), _line(target["target_key"])
    line = f"{failure}; stopped at {kind} {key} (agent {_line(target.get('agent', '-'))})"
    if later is not None:
        line += f", {later} target{'' if later == 1 else 's'} not called"
    print(line, file=sys.stderr)


def _run_all(calls: _Calls, namespace: str) -> int:
    answer = calls.listed([])
    if answer is None:
        return _EXIT_STOPPED
    items, _counts = answer
    if not items:
        _say(f"No schema check is attached in {namespace}.")
        return 0
    tally = dict.fromkeys(_EXIT, 0)
    code = 0
    for n, item in enumerate(items):
        target = {k: item.get(k, "") for k in ("target_kind", "target_key", "agent")}
        word, failure = _run_target(calls, target)
        if failure:
            _stopped(failure, target, len(items) - n - 1)
            code = max(code, _EXIT_STOPPED)
            break
        tally[word] += 1
        code = max(code, _EXIT[word])
    # The command's own calls, which nothing else records: the five after the first
    # sum to the number listed.
    unanswered = len(items) - sum(tally.values())
    words = (f"{word} {count}" for word, count in tally.items())
    _say(f"listed {len(items)}", *words, f"unanswered {unanswered}")
    return code


def _cmd_run(args: argparse.Namespace, answered: list[dict[str, Any]]) -> int:
    wrong = _wrong_run(args)
    if wrong:
        print(wrong, file=sys.stderr)
        return 2
    calls = _calls(args, answered)
    if calls is None:
        return 2
    if args.all:
        return _run_all(calls, args.namespace)
    target = _target_body(args)
    word, failure = _run_target(calls, target)
    if failure:
        _stopped(failure, target)
        return _EXIT_STOPPED
    return _EXIT[word]


def _target_body(args: argparse.Namespace) -> dict[str, Any]:
    """The target as the ops take it; without --agent the op's default applies."""
    target = {"target_kind": args.kind, "target_key": args.target_key}
    if args.agent is not None:
        target["agent"] = args.agent
    return target


def _address(args: argparse.Namespace) -> tuple[str, str, str]:
    """The target's cells on a line: its kind, its key and its agent."""
    return args.kind, args.target_key, "-" if args.agent is None else args.agent


def _say_no_check(args: argparse.Namespace) -> None:
    kind, key, agent = _address(args)
    _say(f"No schema check is attached to {kind} {key} (agent {agent}) in {args.namespace}.")


def _cmd_show(args: argparse.Namespace, answered: list[dict[str, Any]]) -> int:
    calls = _calls(args, answered)
    if calls is None:
        return 2
    body = _target_body(args)
    # The time and the range of the limit are the server's to refuse.
    if args.before is not None:
        body["before"] = args.before
    if args.limit is not None:
        body["limit"] = args.limit
    out = calls.check(body)
    if out is None:
        return _EXIT_STOPPED
    if args.json:
        # Not through `_say`: `json.dumps` escapes every control character itself.
        print(json.dumps(out, indent=2, sort_keys=True))
    elif out["found"]:
        _show(out)
    else:
        _say_no_check(args)
    return 0


def _earlier(result: dict[str, Any]) -> str:
    """`current` for a run of the content and the definition the target holds now; else
    which of the two the run was of an earlier one."""
    earlier = [
        f"earlier {what}"
        for what in ("content", "definition")
        if result.get(f"of_current_{what}") is not True
    ]
    return ", ".join(earlier) or "current"


def _show(out: dict[str, Any]) -> None:
    """Print a found check: its line, who declared it, its columns and its results."""
    item = out["item"]
    _check_line(item)
    _say(
        "defined",
        item.get("defined_at", ""),
        item.get("defined_by", ""),
        item.get("definition_id", ""),
    )
    objects = _objects(item.get("objects"))
    _say("objects", len(objects))
    for o in objects:
        _say(".".join(_name(o)), o.get("type", ""), indent="  ")
    results = _objects(out.get("results"))
    _say("results", len(results))
    for r in results:
        _say(
            r.get("result_id", ""),
            r.get("checked_at", ""),
            r.get("outcome", ""),
            _detail(r),
            r.get("checked_by", ""),
            _earlier(r),
            indent="  ",
        )
        _say_findings(r, "    ")
    if out.get("next_before") is not None:
        _say("older", out["next_before"])


def _names_a_column(entry: object) -> bool:
    """Whether a file's entry names a column as text. `type` may be left out: the column
    must then only exist."""
    if not isinstance(entry, dict):
        return False
    texts = (*(entry.get(f) for f in _NAME_FIELDS), entry.get("type", ""))
    return all(isinstance(t, str) for t in texts)


def _wrong_declaration(source: object, objects: object) -> str:
    """Why a file's `source` and `objects` are no declaration; '' when they are one. The
    names, the types, the ceilings and the source are the server's to refuse."""
    if not isinstance(source, str) or not source:
        return "source must be the name of a registered source"
    if not isinstance(objects, list) or not objects:
        return "objects must list at least one column; detach removes a check"
    seen: set[tuple[str, ...]] = set()
    for n, entry in enumerate(objects):
        if not _names_a_column(entry):
            return f"objects[{n}] needs database, table and column as text"
        if _name(entry) in seen:
            return f"objects[{n}]: {'.'.join(_name(entry))} is declared twice"
        seen.add(_name(entry))
    return ""


def _declaration(args: argparse.Namespace) -> tuple[str, list[dict[str, str]]] | None:
    """The source and the objects the file of `--from` declares, each object with its
    type as written, or None once the reason is printed."""
    wrong = "expected a JSON object that holds source and objects"
    held = _json_file(args.from_file, "--from", dict, wrong)
    if held is None:
        return None
    # The answer of `show --json` holds the declaration in `item`; no other key is read.
    if isinstance(held.get("item"), dict):
        held = held["item"]
    source, objects = held.get("source"), held.get("objects")
    wrong = _wrong_declaration(source, objects)
    if wrong:
        print(f"--from: {_line(wrong)}", file=sys.stderr)
        return None
    return source, [{**{f: o[f] for f in _NAME_FIELDS}, "type": o.get("type", "")} for o in objects]


def _content_hash(calls: _Calls, args: argparse.Namespace) -> str | None:
    """The hash of the content the target holds now, read as the caller, or None once
    the reason is printed. Only the row a check can bind counts: `memory.get` answers a
    key that has no such row with the newest row of another agent or session."""
    kind, key, agent = _address(args)
    if kind == "memory":
        op = _MEMORY_GET
        body: dict[str, Any] = {"agent": agent, "memory_key": key, "fields": list(_MEMORY_FIELDS)}
    else:
        # One line of text; the hash served is the whole document's.
        op, body = _DOCUMENT_GET, {"source_uri": key, "lines": {"start": 1, "end": 1}}
    status, out = calls.send(op, body)
    if status != 200:
        print(_failure(op, status, out), file=sys.stderr)
        return None
    row = (out.get("agent"), out.get("user_id"), out.get("session_id"))
    target = f"{kind} {key} (agent {agent})"
    if out.get("found") is not True or (kind == "memory" and row != (agent, "-", "-")):
        why = "a check binds content the namespace shares. Nothing was saved."
        print(_line(f"no live {target} is shared in {args.namespace}; {why}"), file=sys.stderr)
        return None
    sha = out.get("content_sha256")
    if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        why = "was served without a content hash, so no check binds it. Nothing was saved."
        print(_line(f"{target} {why}"), file=sys.stderr)
        return None
    return sha


def _difference(
    item: dict[str, Any] | None, source: str, objects: list[dict[str, str]]
) -> list[tuple[str, ...]]:
    """The lines that say what the declaration changes in the attached check `item`, or
    adds to a target that has none; no line when it declares what is stored for the
    content as it is now. A type is compared and printed as the server stores it."""
    lines: list[tuple[str, ...]] = []
    stored: dict[tuple[str, ...], str] = {}
    if item is not None:
        stored = {_name(o): str(o.get("type", "")) for o in _objects(item.get("objects"))}
        if item.get("source") != source:
            lines.append(("source", str(item.get("source", "")), source))
        if item.get("of_current_content") is False:
            # The set binds the content as it is now.
            lines.append(("content", "current"))
    declared = {_name(o): unwrap(o["type"]) for o in objects}
    for name in sorted(stored.keys() | declared.keys()):
        column = ".".join(name)
        if name not in stored:
            lines.append(("added", column, declared[name]))
        elif name not in declared:
            lines.append(("removed", column, stored[name]))
        elif stored[name] != declared[name]:
            lines.append(("type", column, stored[name], declared[name]))
    return lines


def _cmd_set(args: argparse.Namespace, answered: list[dict[str, Any]]) -> int:
    if args.kind not in _BOUND_KINDS:
        print("--kind: set binds the content of a memory or a document", file=sys.stderr)
        return 2
    declaration = _declaration(args)
    if declaration is None:
        return 2
    calls = _calls(args, answered)
    if calls is None:
        return 2
    source, objects = declaration
    target = _target_body(args)
    # A server that does not serve the group fails here, before the content is read.
    attached = calls.check({**target, "limit": 1})
    if attached is None:
        return _EXIT_STOPPED
    sha = _content_hash(calls, args)
    if sha is None:
        return _EXIT_STOPPED
    item = attached["item"] if attached["found"] else None
    difference = _difference(item, source, objects)
    cells = (*_address(args), source)
    if args.dry_run:
        # What would be replaced. Whether the server takes the declaration is not told:
        # the op has no dry run.
        _say("attach" if item is None else "change" if difference else "unchanged", *cells)
    else:
        declared = {"if_match_sha256": sha, "source": source, "objects": objects}
        out = calls.written({**target, **declared}, attaches=True)
        if out is None:
            return _EXIT_STOPPED
        stored = (out["item"].get("definition_id", ""), out["item"].get("state", ""))
        if not out["changed"]:
            _say("unchanged", *cells, *stored)
            return 0
        _say("attached" if item is None else "changed", *cells, *stored)
    for line in difference:
        _say(*line, indent="  ")
    return 0


def _cmd_detach(args: argparse.Namespace, answered: list[dict[str, Any]]) -> int:
    calls = _calls(args, answered)
    if calls is None:
        return 2
    target = _target_body(args)
    if args.dry_run:
        out = calls.check({**target, "limit": 1})
        if out is None:
            return _EXIT_STOPPED
        if out["found"]:
            item = out["item"]
            objects = _objects(item.get("objects"))
            _say("detach", *_address(args), item.get("source", ""), len(objects))
        else:
            _say_no_check(args)
        return 0
    # No read: the op detaches a check whose target is gone, and sends no hash for it.
    out = calls.written({**target, "objects": []}, attaches=False)
    if out is None:
        return _EXIT_STOPPED
    if out["changed"]:
        _say("detached", *_address(args))
    else:
        _say_no_check(args)
    return 0
