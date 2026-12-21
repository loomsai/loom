"""The lines a command prints on standard error about an op's answer: the fields the
server did not apply (`ignored_args`) and what the answer is missing (`degraded`); a field
the command sent that the server did not apply, which ends the command with 1; why a
call failed, which every command reports alike; and a command line printed for the
person to run next.

The first two read the answer as the op returned it. Every name, entry and error text is
shown with its characters that are not printable escaped, so text a server stored never
drives the terminal.

A printed command is one line a POSIX shell splits into the words of a command the
parser takes, and it carries each of `--org`, `--server` and `--profile` the printing run
was given: run as printed, it acts on the server and org that run acted on, or sends no
request. What the run read from the environment or the stored session is not printed:
the next command in the same shell reads the same. `loom login` is the exception,
because it reads no stored session: it signs in at `--server`, else `LOOM_BASE_URL`,
else localhost, and replaces the session its profile holds. A printed `loom login` of a
run given no `--server` names the server of the stored session that run asked: the
session of its `--profile`, or the default profile's for a run given neither option
and no `LOOM_BASE_URL`, else the client config file's `url` it called (`login_words`).

A word of a printed command has its characters that are not printable escaped, as the
text of an answer has. The words a command prints back as its run was given them are
the exception (`typed_command`): an escape there would reach the next run as other
text than the person typed.

`--org` is printed where the printed command sends it as the org of its call. A printed
`loom login`, where `--org` selects the cell to sign in at, and `loom call --list`,
`loom call <op> --help` and `loom call /path`, which send no org, carry `--server` and
`--profile` alone (`server_words`, `login_words`).

The server address is printed without any `user:password@`, query or fragment, by the
rule every text of the SDK that names a server shows it through
(`loom._address.server_shown`). Its `SERVER_PLACEHOLDER` stands in for an address that
cannot be shown: `--server` is never left out for a run that gave it.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from loom._address import server_shown
from loom._not_applied import not_applied
from loom.cli_declaration import WITHHELD_HINT, refusal_hint
from loom.cli_docs import _escaped, refused_lines
from loom.credentials import config_value, held_elsewhere, signed_in_server
from loom.errors import LoomError, NotAppliedError, OlderReplicaError
from loom.session_protection import SessionProtectionUnavailable

# What a request that fails raises, a declared command's withheld answer included.
FAILURES = (LoomError, httpx.HTTPError, ValueError, OSError, SessionProtectionUnavailable)


# The options that select a server, an org and a stored session, with the name each has
# on the parsed arguments.
_SESSION_OPTIONS = (("--org", "org"), ("--server", "server"), ("--profile", "profile"))


def utc_minute(value: object) -> str:
    """A time of an answer as `2026-12-13 15:05 UTC`; a value that reads as no time, as
    it is, on one line."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return _escaped(value)
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.strftime("%Y-%m-%d %H:%M UTC")


def option(flag: str, value: str) -> list[str]:
    """An option and its value as a printed command carries them: one word when the
    value begins with `-`, which as a word of its own a parser reads as an option."""
    return [f"{flag}={value}"] if value.startswith("-") else [flag, value]


def session_words(args: argparse.Namespace, *, org: str | None = None) -> list[str]:
    """The `--org`, `--server` and `--profile` the run was given, as a printed command
    repeats them; `org`, when given, in place of the run's own."""
    given = {name: getattr(args, name, None) for _, name in _SESSION_OPTIONS}
    if org is not None:
        given["org"] = org
    if given["server"]:
        given["server"] = server_shown(str(given["server"]))
    return [
        word
        for flag, name in _SESSION_OPTIONS
        if given[name]
        for word in option(flag, str(given[name]))
    ]


def server_words(args: argparse.Namespace) -> list[str]:
    """The `--server` and `--profile` the run was given, for a printed command that does
    not send `--org` as the org of a call: `loom call --list`, `loom call <op> --help`
    and `loom call /path`, which send none."""
    return session_words(args, org="")


def login_words(args: argparse.Namespace) -> list[str]:
    """The `--server` and `--profile` of a printed `loom login`, where `--org` selects a
    cell and is left out. `loom login` signs in at `--server`, else `LOOM_BASE_URL`, else
    localhost, never at the server of a stored session, and replaces the session its
    profile holds. So for a run given no `--server` that asked the server of a stored
    session, the server is that one: the session of its `--profile`, or, for a run given
    neither option and with `LOOM_BASE_URL` unset, the default profile's. The profile
    is named only when the run named it, and no server when the profile holds no
    session or the run read its server from `LOOM_BASE_URL`, as `loom login` does. A run
    given neither option whose default profile holds no session called the client config
    file's `url` (`call_server`), which `loom login` does not read: that url is named."""
    profile = getattr(args, "profile", None)
    asked_a_session = profile or not os.environ.get("LOOM_BASE_URL")
    if asked_a_session and not getattr(args, "server", None):
        stored = signed_in_server(str(profile) if profile else None)
        if not stored and not profile:
            stored = config_value("url").rstrip("/")
        if stored:
            return [*option("--server", server_shown(stored)), *server_words(args)]
    return server_words(args)


def sign_in(args: argparse.Namespace, *, quoted: bool = True) -> str:
    """What a run with no credential, or a refused one, is told to do: run the sign-in
    with `login_words`, the command in backticks when `quoted`. A run given no `--profile`
    at a server the default profile holds no session for, while it holds one for another,
    gets the line `loom whoami` prints instead (`credentials.held_elsewhere`): that
    sign-in would replace the profile's session and end it."""
    server = getattr(args, "server", None) or os.environ.get("LOOM_BASE_URL")
    if server and not getattr(args, "profile", None) and (held := held_elsewhere(server)):
        return held
    login = printed_command(["loom", "login"], login_words(args))
    return f"run `{login}`" if quoted else f"run {login}"


def shell_command(words: Sequence[str], session: Sequence[str], after: Sequence[str] = ()) -> str:
    """`words`, the session options, then `after`, as one line a POSIX shell splits back
    into the same words. The exact text: for a field of a `--json` object, and for a
    caller that escapes the line itself."""
    return shlex.join([*words, *session, *after])


def printed_command(words: Sequence[str], session: Sequence[str], after: Sequence[str] = ()) -> str:
    """`shell_command` on one terminal line: every character that is not printable is
    written as its escape, whatever a stored key or id holds."""
    return _escaped(shell_command(words, session, after))


def session_tail(session: Sequence[str]) -> str:
    """The session options as the end of a command printed as text: a space, then the
    word quoted for a shell and escaped, for each. For a line that holds a placeholder a
    shell quote would change (`<namespace>`), or that is built on the program as run."""
    return "".join(f" {_escaped(shlex.quote(word))}" for word in session)


def typed_command(
    words: Sequence[str], session: Sequence[str], answered: Sequence[str] = ()
) -> str:
    """The command a run was given, printed for the person to run again with words of an
    answer after it. `words` and the session options are the exact text of
    `shell_command`: a shell passes an escape as its own characters, so a typed value
    printed escaped would be sent as other text than the run that printed it sent.
    `answered` is the server's text: quoted and escaped, word by word."""
    return shell_command(words, session) + session_tail(answered)


def _entries(answer: object, key: str) -> list[Any]:
    value = answer.get(key) if isinstance(answer, Mapping) else None
    return value if isinstance(value, list) else []


def ignored_line(answer: object) -> str:
    """`not applied by the server: <name>, <name>` for the answer's `ignored_args`, each
    name with the field the server guessed for it (`did_you_mean`); "" when it names none."""
    names = _entries(answer, "ignored_args")
    if not names:
        return ""
    guesses = answer.get("did_you_mean") if isinstance(answer, Mapping) else None
    if not isinstance(guesses, Mapping):
        guesses = {}
    shown = []
    for name in names:
        guess = guesses.get(name) if isinstance(name, str) else None
        shown.append(_escaped(name) + (f" (did you mean {_escaped(guess)}?)" if guess else ""))
    return f"not applied by the server: {', '.join(shown)}"


def notes(answer: object) -> list[str]:
    """What a text command prints on standard error after its output: the line of ignored
    fields when there is one, then `degraded: <entry>` for each entry of the answer's
    `degraded`, in the answer's order."""
    ignored = ignored_line(answer)
    return [
        *([ignored] if ignored else []),
        *(f"degraded: {_escaped(entry)}" for entry in _entries(answer, "degraded")),
    ]


def print_note_lines(lines: Iterable[str]) -> None:
    """After a command's output, on standard error: each of `lines` once, in order. A
    command that keeps nothing of a page keeps the page's `notes` and prints them with
    this."""
    # A script reads standard output alone, and reads it whole before these lines.
    sys.stdout.flush()
    for note in dict.fromkeys(lines):
        print(note, file=sys.stderr)


def print_notes(*answers: object) -> None:
    """After a command's output, on standard error: the lines of `notes` for each of
    `answers`, in order, each line once. An answer that is `None` or holds neither key
    prints nothing."""
    print_note_lines(line for answer in answers for line in notes(answer))


# A server a release behind serves a call without the fields it does not know and names
# them in `ignored_args`. A command that sent such a field reports it as not applied and
# exits 1, never as a success; `print_notes` stays for the fields it did not send. The
# server package's commands print the same words (`server.cli._client`); a test holds
# the two equal.
NOT_APPLIED_LINE = "not applied by this server: {fields}; {then}"
THEN_RETRY = "try again after the upgrade"


def stored_without(fields: Sequence[str], what: str = "the call") -> str:
    """The end of the line for a write the server stored without `fields`, which a retry
    would not change: 'the server stored the call without it' (one field) or '... without
    them'."""
    return f"the server stored {what} without {'them' if len(fields) > 1 else 'it'}"


def not_applied_line(fields: Sequence[str], then: str = THEN_RETRY) -> str:
    """`NOT_APPLIED_LINE` for `fields`, or for 'a field' when none is named."""
    return NOT_APPLIED_LINE.format(fields=", ".join(fields) or "a field", then=then)


def unapplied(answer: object, sent: Iterable[str]) -> list[str]:
    """`not_applied` for an answer of any shape: none unless it is an object whose
    `ignored_args` is a list."""
    if isinstance(answer, Mapping) and isinstance(answer.get("ignored_args"), list):
        return not_applied(answer, sent)
    return []


def refuse_unapplied(answer: object, sent: Iterable[str], *, then: str = THEN_RETRY) -> int | None:
    """On standard error, `NOT_APPLIED_LINE` for the fields of `sent` the answer ignored,
    and 1; None when every sent field was applied. A command whose write stands passes its
    `then` (`stored_without(...)`), so it never tells the person to resend that write."""
    missed = unapplied(answer, sent)
    if not missed:
        return None
    # A script reads standard output alone, and reads it whole before this line.
    sys.stdout.flush()
    print(not_applied_line(missed, then), file=sys.stderr)
    return 1


def report(cmd: str, e: Exception) -> None:
    """Why `loom <cmd>` failed, on standard error: one line, then what the refusal's
    detail adds (its reason, each error it lists and how many more it counted) and the
    notes on the exception (`add_note`), then the hint of an answer withheld or of a call
    refused for want of a declaration. A field the call sent that the server did not apply
    is the one line of `NOT_APPLIED_LINE`; a write left unguarded (`OlderReplicaError`)
    keeps its own words, since it means another thing."""
    if isinstance(e, NotAppliedError) and not isinstance(e, OlderReplicaError):
        then = stored_without(e.fields) if e.stored else THEN_RETRY
        print(
            f"loom {cmd}: {not_applied_line([_escaped(f) for f in e.fields], then)}",
            file=sys.stderr,
        )
        return
    print(f"loom {cmd}: {_escaped(e)}", file=sys.stderr)
    if isinstance(e, SessionProtectionUnavailable):
        print(WITHHELD_HINT, file=sys.stderr)
    detail = getattr(e, "detail", None) or {}
    reason = detail.get("reason")
    if isinstance(reason, str) and reason:
        # The detail's `reason`: on a refused resolve the code a script reads.
        print(f"  reason: {_escaped(reason)}", file=sys.stderr)
    for named in refused_lines(detail):
        print(named, file=sys.stderr)
    for note in getattr(e, "__notes__", ()):
        print(f"  {_escaped(note)}", file=sys.stderr)
    if hint := refusal_hint(str(getattr(e, "code", ""))):
        print(hint, file=sys.stderr)
