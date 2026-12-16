"""`loom knowledge query-history add|list|remove`: a namespace's registered ClickHouse
sources over a running server's `knowledge.query_history.*` ops, as the token's
principal. `add` reads the account's password from standard input, at a terminal from a
prompt that does not echo, or from an environment variable `--password-env` names: no
argument takes it and no line the command prints holds it. `remove` is a dry run unless
`--apply` is passed. The server holds every rule and every refusal's words; the command
keeps nothing between two runs."""

from __future__ import annotations

import argparse
import getpass
import os
import shlex
import sys
import warnings
from typing import Any

from server.cli._apply import add_apply_flags
from server.cli._client import option, printed_command, session_words
from server.cli.knowledge_source import _call, _common, _one_line, _principal

_ADD = "knowledge.query_history.add"
_LIST = "knowledge.query_history.list"
_REMOVE = "knowledge.query_history.remove"
# not a setting: the op's own maximum, which a namespace's registrations cannot pass
LIST_LIMIT = 1000

_NAMESPACE = "The namespace the source is registered in"
_NAME = "The registration's name in the namespace"
_GROUP_HELP = (
    "A namespace's ClickHouse sources for schema checks and definition drafts, over a "
    "running server."
)
_ADD_HELP = (
    "Register a read-only ClickHouse source in the namespace; the server probes it with "
    "the account and stores nothing when the probe fails (knowledge.query_history.add, "
    "namespace admin). The password is read from standard input, at a terminal from a "
    "prompt that does not echo, or from the environment variable --password-env names; "
    "no flag takes the password itself. A name that is registered is refused: remove it "
    "first."
)
_LIST_HELP = (
    "List the namespace's registered ClickHouse sources, one line each: name, host and "
    "port, databases, and whether the query log is read (knowledge.query_history.list, "
    "namespace admin). No answer holds a password; --json prints the answer whole."
)
_REMOVE_HELP = (
    "Remove a source's registration and clear its stored password "
    "(knowledge.query_history.remove, namespace admin). Without --apply it is a dry run: "
    "it prints the registration and removes nothing. Drafts and definitions already made "
    "are kept. A schema check that names the source answers unable until a source of "
    "that name is registered again."
)

_PROMPT = "Password of the source's account: "
# It does not repeat the variable's name: argparse reads `--password VALUE` as an
# abbreviation of `--password-env VALUE`, so a password typed there arrives as the name.
_NO_VARIABLE = (
    "--password-env names an environment variable that is not set. No flag takes the "
    "password itself: name a variable that holds it, or pipe it on standard input."
)
_NO_HIDING = (
    "this terminal cannot hide what is typed, so no password was asked for. Use "
    "--password-env, or pipe the password on standard input."
)
_NOTHING_READ = (
    "no password was read from standard input. Pipe it, type it at the prompt, or name a "
    "variable with --password-env (a variable set to the empty string gives an empty "
    "password)."
)
_DRAFTING_OFF = "Definition drafting from query history is off on this deployment."


def register_knowledge_query_history_cli(ksub: Any) -> None:
    p = ksub.add_parser("query-history", help=_GROUP_HELP)
    qsub = p.add_subparsers(dest="query_history_command", required=True)
    # The description puts the whole text on the command's own help page.
    p_add = qsub.add_parser("add", help=_ADD_HELP, description=_ADD_HELP)
    _common(p_add, _NAMESPACE)
    p_add.add_argument("name", help=_NAME)
    p_add.add_argument("--host", required=True, help="The source's ClickHouse host")
    p_add.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="N",
        help="The ClickHouse HTTP interface port (default: 8443)",
    )
    p_add.add_argument(
        "--insecure", action="store_true", help="Connect over HTTP without TLS (default: TLS)"
    )
    p_add.add_argument("--user", required=True, help="The read-only ClickHouse account")
    p_add.add_argument(
        "--database",
        action="append",
        dest="databases",
        required=True,
        metavar="NAME",
        help="A database the source may be read in; repeatable. Only queries that stay "
        "inside the listed databases are read, and a schema check declares columns in "
        "them only",
    )
    p_add.add_argument(
        "--cluster",
        default=None,
        metavar="NAME",
        help="The ClickHouse cluster whose replicas' query logs are read (default: the "
        "connected node only)",
    )
    p_add.add_argument(
        "--no-query-log",
        action="store_true",
        help="Register the source for schema checks only: its query log is never read "
        "and no definition is drafted from it",
    )
    p_add.add_argument(
        "--password-env",
        default=None,
        metavar="VAR",
        help="The environment variable that holds the account's password (default: read "
        "from standard input)",
    )
    p_add.set_defaults(func=_cmd_add)
    p_list = qsub.add_parser("list", help=_LIST_HELP, description=_LIST_HELP)
    _common(p_list, _NAMESPACE)
    p_list.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p_list.set_defaults(func=_cmd_list)
    p_remove = qsub.add_parser("remove", help=_REMOVE_HELP, description=_REMOVE_HELP)
    _common(p_remove, _NAMESPACE)
    p_remove.add_argument("name", help=_NAME)
    add_apply_flags(p_remove, writes="remove the registration")
    p_remove.set_defaults(func=_cmd_remove)


def _is_terminal(stream: Any) -> bool:
    """Whether `stream` is a terminal; one that is missing, closed or cannot be asked
    is not."""
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _password(args: argparse.Namespace) -> str | None:
    """The account's password, or None once one line on standard error says why none
    was read. Empty input is no password: only a variable set to the empty string
    gives an empty one."""
    if args.password_env is not None:
        named = os.environ.get(args.password_env)
        if named is None:
            print(_NO_VARIABLE, file=sys.stderr)
        return named
    stdin: Any = sys.stdin  # None in a process started without one
    text = ""
    if _is_terminal(stdin):
        try:
            with warnings.catch_warnings():
                # A terminal that cannot hide typing gets no prompt: `getpass` warns
                # before it reads with the echo on.
                warnings.simplefilter("error", getpass.GetPassWarning)
                text = getpass.getpass(_PROMPT)
        except getpass.GetPassWarning:
            print(_NO_HIDING, file=sys.stderr)
            return None
        except EOFError:
            pass
    else:
        try:
            # ValueError: a closed stream, or bytes that are not UTF-8. A stream that
            # escapes such bytes hands them over as lone surrogates, which do not encode.
            text = stdin.read()
            text.encode()
        except (AttributeError, OSError, ValueError):
            text = ""
        # One trailing line break is the pipe's; other whitespace is the password's.
        text = text[:-2] if text.endswith("\r\n") else text.removesuffix("\n")
    if not text:
        print(_NOTHING_READ, file=sys.stderr)
        return None
    return text


def _cells(source: dict[str, Any]) -> list[str]:
    """A registration's four cells: name, host and port, databases, and its form. Each
    is another admin's text, kept on its line (`_one_line`). A source served without
    `query_log` is a drafting source."""
    return [
        _one_line(str(source.get("name"))),
        _one_line(f"{source.get('host')}:{source.get('port')}"),
        _one_line(", ".join(str(name) for name in source.get("databases") or [])),
        "schema checks only" if source.get("query_log") is False else "query log read",
    ]


def _sources(out: dict[str, Any]) -> list[dict[str, Any]]:
    """The listed registrations, in the answer's order; a row that is not an object is
    skipped."""
    return [source for source in out.get("sources") or [] if isinstance(source, dict)]


def _cmd_add(args: argparse.Namespace) -> int:
    # Nothing is read and nothing is asked before a call can go out.
    if _principal(args) is None:
        return 2
    password = _password(args)
    if password is None:
        return 2
    # A field the person did not set is not sent, so the op's default stands.
    body: dict[str, Any] = {
        "name": args.name,
        "host": args.host,
        "user": args.user,
        "password": password,
        "databases": args.databases,
        **({} if args.port is None else {"port": args.port}),
        **({"secure": False} if args.insecure else {}),
        **({} if args.cluster is None else {"cluster": args.cluster}),
        **({"query_log": False} if args.no_query_log else {}),
    }
    answered: dict[str, Any] = {}

    def show(out: dict[str, Any]) -> None:
        answered.update(out)
        print("\t".join(["registered", *_cells(out)]))

    code = _call(args, _ADD, body, show=show)
    # A server that does not know the field names it in `ignored_args` and serves none.
    drafting = answered.get("query_log") is not False or "query_log" in (
        answered.get("ignored_args") or []
    )
    if code != 0 or not (args.no_query_log and drafting):
        return code
    # The source is stored and its query log is read: the person decides, so the
    # command names the removal and sends none.
    remove = ["loom", "knowledge", "query-history", "remove", args.name]
    remove += [*option("--namespace", args.namespace), "--apply"]
    print(
        f"The server stored {shlex.quote(args.name)} as a drafting source: it does not know "
        "sources for schema checks only yet, so its query log is read to draft definitions. "
        f"Remove it with: {printed_command(remove, session_words(args))}",
        file=sys.stderr,
    )
    return 1


def _cmd_list(args: argparse.Namespace) -> int:
    def show(out: dict[str, Any]) -> None:
        sources = _sources(out)
        for source in sources:
            print("\t".join(_cells(source)))
        if not sources:
            print(f"No query-history source is registered in {args.namespace}.")
        if out.get("enabled") is False:
            print(_DRAFTING_OFF, file=sys.stderr)

    # With no `show`, `_call` prints the op's answer as JSON.
    return _call(args, _LIST, {"limit": LIST_LIMIT}, show=None if args.json else show)


def _cmd_remove(args: argparse.Namespace) -> int:
    missing = f"No query-history source named {args.name} is registered in {args.namespace}."

    def show_dry_run(out: dict[str, Any]) -> None:
        found = [s for s in _sources(out) if s.get("name") == args.name]
        print("\t".join(["remove", *_cells(found[0])]) if found else missing)

    def show_removed(out: dict[str, Any]) -> None:
        print(f"removed\t{_one_line(args.name)}" if out.get("removed") is True else missing)

    if args.dry_run:
        # One read and no remove: the registration is found in the namespace's own list.
        return _call(args, _LIST, {"limit": LIST_LIMIT}, show=show_dry_run)
    return _call(args, _REMOVE, {"name": args.name}, show=show_removed)
