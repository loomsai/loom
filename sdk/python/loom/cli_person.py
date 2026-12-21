"""What the commands a person reads at a terminal share: the session, the check that the
server serves an op, the sentences they print, how they print times, days and tables,
the way the dashboard writes them, whether a person or an agent's shell runs them, and
the consumer that tells the server which of the two answered a question."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sys
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from loom.cli_declaration import workload_agent
from loom.cli_docs import EXIT_FAILED, _escaped, docs_session, on_terminal, refused_lines

if TYPE_CHECKING:
    from loom.agent import Agent
    from loom.errors import LoomError

# The sentences these commands print, each once; the dashboard and the coding-agent
# plugins print the same words.
TEXT: Mapping[str, str] = {
    "no_readable_run": (
        "No run you can read is linked. Runs are shared through a team namespace or a grant."
    ),
    "pr_history_off": (
        "PR history is off on this deployment: an operator sets LOOM_CODE_PR_HISTORY_ENABLED=true."
    ),
    "repo_not_indexed": (
        "This repository is not indexed on this Loom: add it with Add repository on the "
        "Repositories page."
    ),
    "before_pr_history": "These lines were last changed before Loom's PR history begins ({since}).",
    "details_hidden": (
        "Details hidden: ask {person} for read on {namespace}, or share a team namespace"
    ),
    "no_such_run": "No run you can read has this id",
    "not_served": "loom {cmd}: the server does not serve {op}",
}
# How an answer reached Loom, in the words the dashboard prints, and what an answer to a
# question does. tests/fixtures/run_words.json holds them; the installed SDK cannot read
# it, so tests/unit/test_cli_person.py keeps these equal to it. `<maker>` stands for the
# agent that answered and `<person>` for the person a question is for.
ANSWERED_VIA_WORDS: Mapping[str, str] = {
    "dashboard": "answered in the dashboard",
    "in_session": "answered in session",
    "cli": "answered in a terminal",
    "mcp": "answered by an agent (<maker>)",
    "agent_http": "answered by an agent's shell (<maker>)",
    "http": "answered through the API",
}
ANSWER_NOTES: Mapping[str, str] = {
    "anyone": (
        "Later questions like this one will be answered with your choice, without asking anyone."
    ),
    "you": (
        "Later questions to you like this one will be answered with your choice, without "
        "asking you."
    ),
    "other": "Your answer unblocks <person>'s agent. It is not reused for later questions.",
    "final": "An answer can't be changed once it is sent.",
}
# How a run's commit or pull request was linked to it, why a commit is not linked yet,
# what a run's page says when it waits on questions none of which the reader can read,
# the clients whose runs a Loom plugin begins, what a run with no summary says, and what
# each other section of a run says when it holds nothing. The fixture holds these too.
LINK_SOURCE_WORDS: Mapping[str, str] = {
    "explicit": "by PR number",
    "branch": "by branch",
    "trailer": "by trailer",
    "sha": "by commit",
    "direct": "pushed to trunk",
}
PENDING_CAUSE_WORDS: Mapping[str, str] = {
    "pr_history_off": "Waiting for PR history: an operator turns it on",
    "repo_not_indexed": "Waiting for this repository to be indexed",
    "not_merged": "Not merged yet",
}
UNREAD_QUESTION = "It waits on a question in an inbox you do not read."
PLUGIN_CLIENTS: tuple[str, ...] = ("claude-code", "codex")
SUMMARY_EMPTY: Mapping[str, str] = {
    "plugin_active": "Written when the run ends.",
    "plugin_closed": "Not recorded: conversation recording is off for this session.",
    "other": "No summary recorded.",
}
SECTION_EMPTY: Mapping[str, str] = {
    "checks": "No checks reported",
    "requirements": "No requirements declared for this run.",
    "code": "No commits linked yet",
    "intents": "No edited or declared paths",
    "intents_expired": "Edited paths are kept for 30 days.",
    "decisions": "No decisions recorded under this run",
    "questions": "No questions asked",
}
# The consumer a command's calls carry: a person at a terminal, or an agent's shell, which
# speaks for the agent. The server records a question's answer as given in a terminal
# (`cli`) or by an agent's shell (`agent_http`) from it.
CLI_CONSUMER = "loom-cli"
CLI_AGENT_CONSUMER = "loom-cli-agent"
# The narrowest a `table` cell is cut to, unless the caller names another.
CELL_FLOOR = 12
# Variables a coding agent's shell carries: Claude Code's, a Loom plugin's run id, and the
# Codex sandbox's.
AGENT_MARKERS: tuple[str, ...] = (
    "CLAUDECODE",
    "LOOM_RUN_ID",
    "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED",
)
_ELLIPSIS = "…"


@contextlib.asynccontextmanager
async def person_session(
    args: argparse.Namespace,
    base_url: str | None,
    *,
    consumer: str = "",
    quiet: bool = False,
    defaults_namespace: bool = True,
    plane: bool = False,
) -> AsyncIterator[Agent]:
    """An agent with the stored session on `--namespace` and `--org`, each from the token
    unless given (the default namespace said on standard error unless `quiet`; none with
    no `--namespace` unless `defaults_namespace`; the code plane's org for a `*` token
    where `plane`), labelled `consumer` ('' leaves the label to the token), closed on the
    way out."""
    async with docs_session(
        args,
        base_url,
        consumer=consumer,
        quiet=quiet,
        defaults_namespace=defaults_namespace,
        plane=plane,
    ) as agent:
        yield agent


async def require_op(agent: Agent, cmd: str, *ops: str) -> int | None:
    """2, with the refusal printed, when the server does not serve one of `ops`; None
    when it serves them all."""
    caps = await agent.capabilities()
    for op in ops:
        if not caps.has(op):
            print(_escaped(TEXT["not_served"].format(cmd=cmd, op=op)), file=sys.stderr)
            return EXIT_FAILED
    return None


def refusal(cmd: str, err: LoomError) -> str:
    """A refusal of the server, or why it could not be reached, on one line with its
    reason (the error code when it names none)."""
    message = err.detail.get("message") or str(err)
    reason = err.detail.get("reason") or err.code
    return _escaped(f"loom {cmd}: {message} ({reason})")


def refused(cmd: str, err: LoomError) -> int:
    """Print the `refusal`, then each error it lists and how many more the server
    counted (`refused_lines`); exit 2."""
    print(refusal(cmd, err), file=sys.stderr)
    for named in refused_lines(err.detail):
        print(named, file=sys.stderr)
    return EXIT_FAILED


def _seconds(at: object) -> float | None:
    """Unix seconds of a datetime, an ISO-8601 text or a number; None when it is none."""
    if isinstance(at, datetime):
        stamp = at if at.tzinfo else at.replace(tzinfo=UTC)
        return stamp.timestamp()
    if isinstance(at, int | float) and not isinstance(at, bool):
        return float(at)
    if isinstance(at, str) and at.strip():
        try:
            return _seconds(datetime.fromisoformat(at.strip().replace(" ", "T")))
        except ValueError:
            return None
    return None


def ago(at: object, *, now: float | None = None) -> str:
    """How long ago `at` was, as the dashboard says it: "just now" under a minute, then
    whole units rounded down ("4 min ago", "3 h ago", "2 d ago"); "-" when `at` is not a
    time."""
    when = _seconds(at)
    if when is None:
        return "-"
    gone = (time.time() if now is None else now) - when
    if gone < 60:
        return "just now"
    if gone < 3600:
        return f"{int(gone // 60)} min ago"
    if gone < 86400:
        return f"{int(gone // 3600)} h ago"
    return f"{int(gone // 86400)} d ago"


def _today() -> date:
    """The UTC day: the year `day` leaves unsaid."""
    return datetime.now(UTC).date()


def day(d: date, *, today: date | None = None) -> str:
    """A day as a list row writes it: "Dec 3", or "Dec 3, 2025" in another year than
    `today`'s (the UTC day for None)."""
    this_year = (today or _today()).year
    text = f"{d:%b} {d.day}"
    return text if d.year == this_year else f"{text}, {d.year}"


def day_text(text: object) -> str:
    """`day` of the ISO 8601 date or time `text` holds; '' when it holds none."""
    try:
        return day(date.fromisoformat(str(text)[:10]))
    except ValueError:
        return ""


def cut(text: str, width: int) -> str:
    """`text`, or its first `width - 1` characters and "…" when it is longer than `width`."""
    return text if len(text) <= width else text[: max(width - 1, 0)] + _ELLIPSIS


def table(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    width: int = 0,
    shrink: Sequence[int | tuple[int, int]] = (),
    drop: Mapping[int, int] | None = None,
) -> list[str]:
    """The header, then one line per row: each column padded to its widest cell, columns
    two spaces apart, each line right-stripped. With `width` above 0, each column of
    `drop` is left out first when `width` is below its value; then the `shrink` columns
    are cut in the order given, each no narrower than its floor (an index alone:
    CELL_FLOOR; or `(index, floor)`), ending in "…", until the lines fit. A line the
    floors cannot fit prints whole past them."""
    kept = [i for i in range(len(header)) if not (width > 0 and drop and width < drop.get(i, 0))]
    lines = [[str(line[i]) for i in kept] for line in (header, *rows)]
    widths = [max(len(line[c]) for line in lines) for c in range(len(kept))]
    if width > 0:
        for spec in shrink:
            column, floor = spec if isinstance(spec, tuple) else (spec, CELL_FLOOR)
            if column not in kept:
                continue
            c = kept.index(column)
            over = sum(widths) + 2 * (len(widths) - 1) - width
            if over <= 0:
                break
            widths[c] = max(min(floor, widths[c]), widths[c] - over)
    return [
        "  ".join(cut(cell, w).ljust(w) for cell, w in zip(line, widths, strict=True)).rstrip()
        for line in lines
    ]


def terminal_width() -> int:
    """The terminal's width when standard output is one; 0 when it is piped, whose output
    is never cut."""
    return shutil.get_terminal_size().columns if sys.stdout.isatty() else 0


def agent_session(env: Mapping[str, str] | None = None) -> bool:
    """Whether the command runs in an agent's shell: one of `AGENT_MARKERS` is set, or it
    runs as a workload agent (`workload_agent`)."""
    environ = os.environ if env is None else env
    return any(environ.get(name) for name in AGENT_MARKERS) or workload_agent(environ)


def person_at_terminal(*, need_stdin: bool = False, env: Mapping[str, str] | None = None) -> bool:
    """Whether a person reads the command at a terminal: standard output (and, with
    `need_stdin`, standard input: `on_terminal`) is one, and the command does not run in
    an agent's shell (`agent_session`). A command acts for its person only then; a
    stream that cannot be asked is no terminal."""
    try:
        terminal = on_terminal() if need_stdin else sys.stdout.isatty()
    except (AttributeError, OSError, ValueError):
        return False
    return terminal is True and not agent_session(env)


def answer_consumer() -> str:
    """The consumer of a command whose call can answer for a person: `CLI_CONSUMER` when
    a person can answer at this terminal (`person_at_terminal(need_stdin=True)`), else
    `CLI_AGENT_CONSUMER`, so an agent's shell or a script never answers as a person."""
    return CLI_CONSUMER if person_at_terminal(need_stdin=True) else CLI_AGENT_CONSUMER


def person_name(actor: str) -> str:
    """A person's actor label as the dashboard names them: without `human:`."""
    return actor.removeprefix("human:")


def answered_via_words(via: str, maker: str = "") -> str:
    """How an answer reached Loom, in `ANSWERED_VIA_WORDS`' words, the agent that answered
    named when `maker` is known; "" for a value that names none."""
    words = ANSWERED_VIA_WORDS.get(via, "")
    return words.replace("<maker>", maker) if maker else words.replace(" (<maker>)", "")


def answer_note(addressed_to: str, for_me: bool | None) -> str:
    """What answering an open question does, in `ANSWER_NOTES`' words, then that the
    answer is final. `for_me` says whether the question is for the caller; None when the
    server could not tell, which leaves the final sentence alone."""
    final = ANSWER_NOTES["final"]
    if not addressed_to:
        return f"{ANSWER_NOTES['anyone']} {final}"
    if for_me is None:
        return final
    if for_me:
        return f"{ANSWER_NOTES['you']} {final}"
    other = ANSWER_NOTES["other"].replace("<person>", person_name(addressed_to))
    return f"{other} {final}"
