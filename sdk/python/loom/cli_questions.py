"""`loom questions`: the questions agents asked a person, in the namespaces you read: list
them, read one, answer it or dismiss it.

  loom questions
  loom questions list --all --namespace team --namespace billing
  loom questions show 1a2b3c4d
  loom questions answer 1a2b3c4d 2 --note "The upstream rate-limits bursts."
  loom questions answer 1a2b3c4d recommended
  loom questions answer 1a2b3c4d other --text "Retry twice, then page the on-call."
  loom questions dismiss 1a2b3c4d --reason "Settled in the design review."

The namespaces read are every namespace you can read that can hold questions, at most
20: your token's default namespace, then the rest by name. `--namespace`, which repeats,
names them instead.

`list`, the default, prints the open questions for you and for anyone, oldest first:
the first 8 characters of each id, when it was asked, whom it is for, its inbox and the
question. `--all` lists the questions for other people too. A namespace or an inbox that
could not be read is named on standard error.

An id is the full id, or its first 4 characters or more. A short id is matched against
the open questions of the namespaces read, up to 500 of each inbox, then against the 100
most recently asked closed questions of each inbox known: those that hold an open
question, and each namespace's own question inbox. So the id `list` printed still
reaches a question answered a moment ago. An older question, or one closed in another
inbox, needs its full id.

`show` prints the question, its context, its options numbered with the recommended one
marked, why it is recommended, its links and precedents, whom it is for, its status and
its answer. While it is open, it says what an answer does and how to give one; in an
agent's shell, that an answer from there is recorded as the agent's.

`answer` takes an option's id, the option's number as `show` prints it, `recommended`,
or `other` with `--text` in your own words; `--note` is recorded as the decision's
reasoning. The answer is recorded as a decision in the namespace of the question's
inbox, where you need the writer role, and it cannot be changed. At your terminal it is
recorded as answered in a terminal, and a later question like it is answered with your
choice. In an agent's shell (Claude Code, Codex, a run of the Loom plugins, a workload
agent), or with its input or output piped, it is recorded as answered by an agent's
shell, which settles later questions only where the server turns on
LOOM_QUESTION_PRECEDENT_FROM_AGENTS.

`dismiss` closes an open question with `--reason`: nobody answers it and no decision is
recorded.

`--json` prints the operation's answer: for `list`, the questions with the namespaces
and inboxes read; for `show`, the question's task.

Exit 0 when the command printed what was asked, an empty list included, or made the
change. Exit 1 when no question you can read has the id, when it was already answered
or closed, or when answering or dismissing it needs the writer role you lack. Exit 2
when the command could not run: a usage error, an id that names several questions, a
choice that names no option, a refusal of the server, a server out of reach, or a server
that does not serve `question.answer`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, Stop, _escaped, line
from loom.cli_output import option, print_note_lines, print_notes, session_tail, session_words
from loom.cli_person import (
    ANSWER_NOTES,
    agent_session,
    ago,
    answer_consumer,
    answer_note,
    answered_via_words,
    cut,
    person_name,
    person_session,
    refused,
    require_op,
    table,
    terminal_width,
)
from loom.credentials import SERVER_HELP
from loom.errors import AuthInsufficient, LoomError, NotAppliedError, NotFound
from loom.fleet import Fleet, read_fleet
from loom.questions import (
    CLOSED_STATUSES,
    LISTED_AT_ONCE,
    OPEN_STATUSES,
    default_inbox,
    status_of,
    view_of,
)

if TYPE_CHECKING:
    from loom.agent import Agent

_T = TypeVar("_T")
_R = TypeVar("_R")

CMD = "questions"
ANSWER_OP = "question.answer"
QUESTION_KIND = "question"
# How many of each known inbox's most recently asked closed questions a short id is
# matched against.
CLOSED_READ = 100
# The fewest characters of an id matched as its start.
SHORTEST_ID = 4
# The most open questions one read of an inbox names: `task.list`'s bound.
_INBOX_READ = 500
# What a short id's passes read of a question: enough to match its id and to name it
# among several matches with its status as `view_of` reads it.
_MATCHED_FIELDS = ["task_id", "status", "title", "deadline", "outcome"]
# A question's text as a list row holds it: the task's title is its first 200 characters.
_TITLE_MAX = 200
# How much of a question an id that names several prints.
_MATCH_TITLE_MAX = 60
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEADER = ("ID", "ASKED", "FOR", "INBOX", "QUESTION")
_QUESTION_COLUMN = 4
_DISMISS_REASON = "dismissed from the command line"
# Where a subcommand keeps its `--namespace`s: argparse sets a subcommand's values over
# the command's, so the two lists are kept apart and joined in `run`.
_NAMESPACES_AFTER = "namespace_after_action"
# Every sentence the command prints of its own, once.
TEXT: Mapping[str, str] = {
    "none_for_you": "No questions wait for you.",
    "none_open": "No open questions in the namespaces you read.",
    "for_you": "Questions for you and for anyone; --all lists every question.",
    "more": "More questions wait than the {n} listed.",
    "more_narrow": "More questions wait than the {n} listed: --namespace narrows the list.",
    "lists_every": "This server lists every question.",
    "cannot_tell": "This server cannot tell which questions are for you.",
    "unread": "Could not read {name}",
    "short_id": "Pass at least {shortest} characters of the id.",
    "ambiguous": "Pass more characters of the id.",
    "no_match": (
        "No question you can read starts with {ref}. A short id matches open questions and "
        "the {closed} most recently asked closed ones in each inbox; an older question needs "
        "its full id."
    ),
    "no_such_question": "No question you can read has this id",
    "answer_needs_writer": "Answering needs the writer role on {namespace}.",
    "dismiss_needs_writer": "Dismissing needs the writer role on {namespace}.",
    "agent_answer": "An answer from an agent's shell is recorded as the agent's.",
    "options": "Options (answer with the number or the id):",
    "run_ended": "Asking run ended",
    "pick": "Pick 1 to {n}, an option id, recommended or other.",
    "answered": "Answered {id}: {label}. Recorded as decision {key} in {namespace}.",
    "dismissed_now": "Dismissed {id}.",
    "was_dismissed": "This question was dismissed.",
    "closed": "This question is already {status}.",
}


def _option_keywords(on_subcommand: bool) -> dict[str, Any]:
    """The keywords of an option a subcommand repeats: no default there, so the value
    given before the subcommand (`loom questions --all list`) stands."""
    return {"default": argparse.SUPPRESS} if on_subcommand else {}


def _session_options(p: argparse.ArgumentParser, *, on_subcommand: bool) -> None:
    keywords = _option_keywords(on_subcommand)
    p.add_argument(
        "--namespace",
        action="append",
        dest=_NAMESPACES_AFTER if on_subcommand else "namespace",
        metavar="NS",
        help="read this namespace's questions (repeatable; default: every namespace you read "
        "that can hold questions, at most 20)",
        **keywords,
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer", **keywords)
    p.add_argument("--org", help="its org (default: the token's)", **keywords)
    p.add_argument(
        "--server",
        help=SERVER_HELP,
        **keywords,
    )
    p.add_argument(
        "--profile", help="credentials profile (default: LOOM_PROFILE or 'default')", **keywords
    )


def _list_options(p: argparse.ArgumentParser, *, on_subcommand: bool) -> None:
    p.add_argument(
        "--all",
        action="store_true",
        help="also list the questions for other people",
        **_option_keywords(on_subcommand),
    )


def _action(actions: Any, name: str, help: str) -> argparse.ArgumentParser:
    """A subcommand, with the session options again."""
    p: argparse.ArgumentParser = actions.add_parser(
        name, help=help, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    _session_options(p, on_subcommand=True)
    return p


def _question_id(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "id",
        metavar="ID",
        help=f"the question's id, or its first {SHORTEST_ID} characters or more",
    )


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        CMD,
        help="list the questions agents asked you, read one, answer it or dismiss it",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # `loom questions` alone lists, so the list's options are the command's own too.
    _session_options(p, on_subcommand=False)
    _list_options(p, on_subcommand=False)
    actions = p.add_subparsers(dest="action", metavar="{list,show,answer,dismiss}")
    listing = _action(actions, "list", "the open questions for you and for anyone (the default)")
    _list_options(listing, on_subcommand=True)
    _question_id(_action(actions, "show", "one question with its options, status and answer"))
    answering = _action(actions, "answer", "answer an open question")
    _question_id(answering)
    answering.add_argument(
        "choice",
        metavar="CHOICE",
        help="an option's id, the option's number as `show` prints it, recommended, or other",
    )
    answering.add_argument(
        "--text", default="", help="the answer in your own words; needed with other"
    )
    answering.add_argument(
        "--note", default="", help="why you chose it, recorded as the decision's reasoning"
    )
    dismissing = _action(actions, "dismiss", "close an open question with no answer")
    _question_id(dismissing)
    dismissing.add_argument(
        "--reason", default=_DISMISS_REASON, help=f"why (default: {_DISMISS_REASON!r})"
    )


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom questions`; its exit code."""
    # `loom questions --namespace a show 1a2b --namespace b` reads both.
    args.namespace = [*(args.namespace or ()), *getattr(args, _NAMESPACES_AFTER, ())]
    return asyncio.run(_run(args, base_url, _ACTIONS[args.action or "list"]))


Action = Callable[[argparse.Namespace, "Agent", Fleet], Awaitable[int]]


async def _run(args: argparse.Namespace, base_url: str | None, act: Action) -> int:
    # The session's namespace is the token's default: `--namespace` names what is read.
    session = argparse.Namespace(**{**vars(args), "namespace": None})
    try:
        async with person_session(
            session, base_url, consumer=answer_consumer(), quiet=True
        ) as agent:
            if (code := await require_op(agent, CMD, ANSWER_OP)) is not None:
                return code
            fleet = await read_fleet(agent, agent.namespace, only=args.namespace or ())
            if fleet.namespaces and not args.namespace:
                # Each read is sent from a namespace the membership list holds: the
                # token's default when the rule keeps it. A `--namespace` value is
                # unchecked, so reads then stay on the token's, and the count leaves out
                # a named namespace the caller cannot read.
                agent.namespace = fleet.namespaces[0]
            return await act(args, agent, fleet)
    except Stop as e:
        return e.code
    except LoomError as e:
        return refused(CMD, e)


def _repeated(args: argparse.Namespace) -> list[str]:
    """The options a printed `loom questions` command repeats: the run's `--namespace`s,
    so a short id reaches the same questions, then its session options."""
    named = [word for ns in args.namespace or () for word in option("--namespace", ns)]
    return [*named, *session_words(args)]


def _say(key: str, /, **fields: object) -> None:
    """`TEXT[key]` filled with `fields`, on standard error."""
    print(_escaped(TEXT[key].format_map(fields)), file=sys.stderr)


def _json(answer: object) -> None:
    print(json.dumps(answer, indent=2, default=str))


async def _gathered(items: Sequence[_T], read: Callable[[_T], Awaitable[_R]]) -> list[_R]:
    """`read(item)` for each of `items`, as many at a time as `QuestionsClient.list` reads
    inboxes, in order."""
    out: list[_R] = []
    for at in range(0, len(items), LISTED_AT_ONCE):
        out += await asyncio.gather(*(read(item) for item in items[at : at + LISTED_AT_ONCE]))
    return out


@dataclass(frozen=True, slots=True)
class _ForMe:
    """The open questions for the caller that the `for_me` reads named, and whether a read
    was cut: an inbox holding more open questions for the caller and for anyone than one
    read names. Each id named is the caller's; past a cut, a question may be too."""

    ids: frozenset[str]
    cut: bool

    def claims(self, question_id: str) -> bool | None:
        """Whether the question is for the caller; None when a cut read leaves it open."""
        if question_id in self.ids:
            return True
        return None if self.cut else False


async def _for_me(agent: Agent, inboxes: Sequence[str]) -> _ForMe | None:
    """The open questions for the caller in `inboxes`, as the server tells the caller's
    own spellings apart from another person's; None when it cannot: a server a release
    behind, or an inbox the caller does not read (the asker of a question reads it with
    `task.get` without reading its inbox)."""

    async def read(inbox: str) -> dict[str, Any]:
        return await agent.tasks.list(
            inbox=inbox,
            kinds=[QUESTION_KIND],
            statuses=["blocked"],
            for_me=True,
            fields=["task_id"],
            limit=_INBOX_READ,
        )

    try:
        answers = await _gathered(inboxes, read)
    except (NotAppliedError, NotFound):
        return None
    return _ForMe(
        ids=frozenset(str(t.get("task_id")) for a in answers for t in a.get("tasks") or []),
        cut=any(a.get("truncated") for a in answers),
    )


def _title(question: Mapping[str, Any]) -> str:
    """A question on one line, as long as its task's title."""
    return " ".join(str(question.get("question") or "").split())[:_TITLE_MAX]


def for_whom(question: Mapping[str, Any], mine: Collection[str] | None) -> str:
    """Whom a question is for: anyone, you (its id is in `mine`), or the person named."""
    addressed = str(question.get("addressed_to") or "")
    if not addressed:
        return "For anyone"
    if mine is not None and question.get("question_id") in mine:
        return "For you"
    return f"For {person_name(addressed)}"


# ---------------------------------------------------------------- list


async def _list(args: argparse.Namespace, agent: Agent, fleet: Fleet) -> int:
    every = bool(args.all)
    if not fleet.namespaces:
        # No namespace the rule keeps: nothing is read.
        answer: dict[str, Any] = {
            "questions": [],
            "namespaces_read": [],
            "inboxes_read": [],
            "unreadable": [],
            "truncated": False,
            "for_me_applied": True,
        }
    else:
        answer = await agent.questions.list(all=every, namespaces=fleet.namespaces)
    notes = [] if answer["for_me_applied"] else [TEXT["lists_every"]]
    if args.json:
        _json(answer)
    else:
        mine = await _mine(agent, answer, every=every)
        if every and mine is None:
            notes.append(TEXT["cannot_tell"])
        for text in render_list(answer, fleet, every=every, mine=mine, repeated=_repeated(args)):
            print(line(text))
    read = set(answer["namespaces_read"])
    unread = [*(ns for ns in fleet.namespaces if ns not in read), *answer["unreadable"]]
    notes += [_escaped(TEXT["unread"].format(name=name)) for name in unread]
    print_note_lines(notes)
    return 0


async def _mine(agent: Agent, answer: Mapping[str, Any], *, every: bool) -> Collection[str] | None:
    """The ids of the listed questions that are for the caller; None when the server
    cannot tell. Without `--all`, each listed question is for the caller or for anyone;
    with it, one `for_me` read of each inbox that holds an addressed question decides."""
    rows = answer["questions"]
    if not every:
        return {q["question_id"] for q in rows} if answer["for_me_applied"] else None
    addressed = list(dict.fromkeys(q["inbox"] for q in rows if q.get("addressed_to")))
    if not addressed:
        return ()
    mine = await _for_me(agent, addressed)
    # A cut read still names each listed question for the caller: both reads take an
    # inbox's questions in the server's order, and a listing holds at most the first 100
    # of them, where a `for_me` read names `_INBOX_READ`.
    return None if mine is None else mine.ids


def render_list(
    answer: Mapping[str, Any],
    fleet: Fleet,
    *,
    every: bool,
    mine: Collection[str] | None,
    repeated: Sequence[str],
) -> list[str]:
    """The listing: one row a question under the header, cut to the terminal's width at
    the question; then how many namespaces were read, which questions are listed, and how
    to read one. One sentence when there are none."""
    rows = answer["questions"]
    if not rows:
        lines = [TEXT["none_open" if every else "none_for_you"]]
    else:
        lines = table(
            _HEADER,
            [
                (
                    _escaped(q["question_id"][:8]),
                    ago(q.get("asked_at")),
                    _escaped(for_whom(q, mine)),
                    _escaped(q["inbox"]),
                    _escaped(_title(q)),
                )
                for q in rows
            ],
            width=terminal_width(),
            shrink=(_QUESTION_COLUMN,),
        )
        if answer.get("truncated"):
            # Naming fewer namespaces helps only where more than one was read.
            narrow = len(answer["namespaces_read"]) > 1
            lines.append(TEXT["more_narrow" if narrow else "more"].format(n=len(rows)))
    if note := fleet.note():
        lines.append(note)
    if rows:
        if not every:
            lines.append(TEXT["for_you"])
        lines.append(f"Read one with loom questions show <ID>{session_tail(repeated)}.")
    return lines


# ---------------------------------------------------------------- ids


def _starting(questions: Sequence[Mapping[str, Any]], ref: str) -> list[Mapping[str, Any]]:
    """The questions whose id starts with `ref`, each once."""
    found = {q["question_id"]: q for q in questions if q["question_id"].startswith(ref)}
    return list(found.values())


async def _matched(
    agent: Agent,
    inboxes: Sequence[str],
    statuses: Sequence[str],
    *,
    limit: int,
    newest_first: bool = False,
) -> list[dict[str, Any]]:
    """The questions in `statuses` of each of `inboxes`, up to `limit` of each, with the
    fields `_MATCHED_FIELDS` names. No cut is made across inboxes, as a listing makes
    one. An inbox that is not there, or that the caller does not read, holds none."""

    async def read(inbox: str) -> list[dict[str, Any]]:
        try:
            answer = await agent.tasks.list(
                inbox=inbox,
                kinds=[QUESTION_KIND],
                statuses=list(statuses),
                fields=_MATCHED_FIELDS,
                limit=limit,
                newest_first=newest_first,
            )
        except NotFound:
            return []
        return [view_of(t) for t in answer.get("tasks") or []]

    return [q for rows in await _gathered(inboxes, read) for q in rows]


async def resolve_question(agent: Agent, fleet: Fleet, ref: str) -> str:
    """The id of the question `ref` names: a full id as given; else the one question of
    the fleet's whose id starts with it, open ones first, then the recently closed ones
    of the inboxes known (those that hold an open question and each namespace's default
    inbox), one read an inbox. Raises `Stop` after saying why there is none: 1 for no
    match, 2 for a `ref` too short or one that names several."""
    ref = ref.strip().lower()
    if _UUID.fullmatch(ref):
        return ref
    if len(ref) < SHORTEST_ID:
        _say("short_id", shortest=SHORTEST_ID)
        raise Stop(EXIT_FAILED)
    inboxes: list[str] = []
    if fleet.namespaces:
        inboxes, _ = await agent.questions.open_inboxes(fleet.namespaces)
    # An id a listing printed is among the open ones unless its inbox holds more than
    # `_INBOX_READ` of them.
    found = _starting(await _matched(agent, inboxes, ["blocked"], limit=_INBOX_READ), ref)
    if not found:
        known = list(dict.fromkeys([*inboxes, *(default_inbox(ns) for ns in fleet.namespaces)]))
        closed = await _matched(agent, known, CLOSED_STATUSES, limit=CLOSED_READ, newest_first=True)
        found = _starting(closed, ref)
    if len(found) == 1:
        return str(found[0]["question_id"])
    if not found:
        _say("no_match", ref=ref, closed=CLOSED_READ)
        raise Stop(EXIT_NEGATIVE)
    width = max(len(q["status"]) for q in found)
    for q in found:
        title = cut(_title(q), _MATCH_TITLE_MAX)
        print(_escaped(f"{q['question_id'][:8]}  {q['status']:<{width}}  {title}"), file=sys.stderr)
    _say("ambiguous")
    raise Stop(EXIT_FAILED)


async def _question_task(agent: Agent, question_id: str) -> dict[str, Any]:
    """The question's task; `Stop(1)` when no question the caller reads has the id."""
    try:
        task = await agent.tasks.get(question_id)
    except NotFound:
        task = None
    if task is None or task.get("kind") != QUESTION_KIND:
        _say("no_such_question")
        raise Stop(EXIT_NEGATIVE)
    return task


# ---------------------------------------------------------------- show


async def _run_ended(agent: Agent, question: Mapping[str, Any]) -> bool:
    """Whether the run that asked has closed; False when that run cannot be read."""
    if not question["run_id"]:
        return False
    try:
        answer = await agent.call(
            "run.get", {"namespace": question["run_namespace"], "run_id": question["run_id"]}
        )
    except LoomError:
        return False
    found = answer.get("run") if answer.get("found") else None
    return isinstance(found, Mapping) and str(found.get("status") or "") != "active"


async def _claimed(agent: Agent, question: Mapping[str, Any]) -> bool | None:
    """Whether an open addressed question is for the caller; None for any other question
    and when the server cannot tell."""
    if question["status"] not in OPEN_STATUSES or not question["addressed_to"]:
        return None
    mine = await _for_me(agent, [question["inbox"]])
    return None if mine is None else mine.claims(question["question_id"])


async def _show(args: argparse.Namespace, agent: Agent, fleet: Fleet) -> int:
    task = await _question_task(agent, await resolve_question(agent, fleet, args.id))
    if args.json:
        _json({"found": True, "task": task})
        return 0
    question = view_of(task)
    for_me, ended = await asyncio.gather(_claimed(agent, question), _run_ended(agent, question))
    brief = task.get("brief")
    for text in render_question(
        question,
        precedents=(brief.get("precedents") if isinstance(brief, Mapping) else None) or [],
        for_me=for_me,
        run_ended=ended,
        by_agent=agent_session(),
        repeated=_repeated(args),
    ):
        print(line(text))
    return 0


def _option_lines(question: Mapping[str, Any]) -> list[str]:
    out = [TEXT["options"]]
    for n, opt in enumerate(question["options"], 1):
        marked = " (recommended)" if opt.get("id") == question["recommended"] else ""
        out.append(_escaped(f"  {n}. [{opt.get('id')}] {opt.get('label') or ''}{marked}"))
        if opt.get("why"):
            out.append(_escaped(f"       {opt['why']}"))
    return out


def _link_lines(links: Mapping[str, Any]) -> list[str]:
    out = []
    if files := links.get("files"):
        out.append("Files: " + ", ".join(map(str, files)))
    if links.get("pr_number"):
        out.append(f"Pull request: #{links['pr_number']}")
    if urls := links.get("urls"):
        out.append("Pages: " + ", ".join(map(str, urls)))
    return [_escaped(text) for text in out]


def _precedent_line(precedents: Sequence[Any]) -> list[str]:
    named = [
        f"{p.get('memory_key')} in {p.get('namespace')} "
        f"(similarity {float(p.get('similarity') or 0):.2f})"
        for p in precedents
        if isinstance(p, Mapping)
    ]
    return [_escaped("Precedents: " + "; ".join(named))] if named else []


def _answer_line(question: Mapping[str, Any]) -> list[str]:
    answer = question["answer"]
    if not answer:
        return []
    decision = f"decision {answer['decision_key']} in {answer['decision_namespace']}"
    if question["status"] == "settled_by_precedent":
        return [_escaped(f"Settled by {decision}.")]
    via = answered_via_words(answer["answered_via"])
    said = ", ".join(part for part in (answer["label"] or answer["choice"], via) if part)
    return [_escaped(f"Answer: {said}. Recorded as {decision}.")]


def render_question(
    question: Mapping[str, Any],
    *,
    precedents: Sequence[Any],
    for_me: bool | None,
    run_ended: bool,
    by_agent: bool,
    repeated: Sequence[str],
) -> list[str]:
    """One question as lines: its text and context, its options numbered, why the
    recommended one, links, precedents, whom it is for, status, its answer, whether the
    asking run ended, and while it is open what an answer does and how to give one. In an
    agent's shell (`by_agent`), the note says an answer from there is the agent's."""
    out = [_escaped(text) for text in str(question["question"]).splitlines()]
    out += [_escaped(text) for text in str(question["context"]).splitlines()]
    out += _option_lines(question)
    if question["recommended_reason"]:
        out.append(_escaped(f"Recommended because: {question['recommended_reason']}"))
    out += _link_lines(question["links"])
    out += _precedent_line(precedents)
    mine = (question["question_id"],) if for_me else ()
    out.append(_escaped(for_whom(question, mine)))
    status = question["status"].replace("_", " ")
    asked = f"asked {ago(question['asked_at'])} in {question['inbox']}"
    out.append(_escaped(f"Status: {status}, {asked}"))
    out += _answer_line(question)
    if run_ended:
        out.append(TEXT["run_ended"])
    if question["status"] in OPEN_STATUSES:
        if by_agent:
            note = f"{TEXT['agent_answer']} {ANSWER_NOTES['final']}"
        else:
            note = answer_note(question["addressed_to"], for_me)
        out.append(_escaped(note))
        out.append(
            f"Answer: loom questions answer {question['question_id'][:8]}"
            f"{session_tail(repeated)} <number or id> [--note N]; recommended and other "
            "--text T also work."
        )
    return out


# ---------------------------------------------------------------- answer and dismiss


def choice_of(given: str, options: Sequence[Mapping[str, Any]]) -> str | None:
    """The choice `given` names: an option's id (which wins over a number, since an id may
    be digits), the id of the option numbered `given` from 1, `recommended` or `other`;
    None for anything else."""
    ids = [str(opt.get("id") or "") for opt in options]
    if given in ids or given in ("recommended", "other"):
        return given
    if given.isascii() and given.isdecimal() and 1 <= int(given) <= len(ids):
        return ids[int(given) - 1]
    return None


async def _answer(args: argparse.Namespace, agent: Agent, fleet: Fleet) -> int:
    question_id = await resolve_question(agent, fleet, args.id)
    task = await _question_task(agent, question_id)
    namespace = str(task.get("namespace") or "")
    options = view_of(task)["options"]
    choice = choice_of(args.choice, options)
    if choice is None:
        _say("pick", n=len(options))
        return EXIT_FAILED
    try:
        answer = await agent.questions.answer(
            question_id,
            choice,
            text=args.text,
            note=args.note,
            namespace=namespace,
        )
    except LoomError as e:
        return answer_refused(e, question_id, namespace, _repeated(args))
    if args.json:
        _json(answer)
    else:
        given = answer.get("answer") or {}
        print(
            line(
                TEXT["answered"].format(
                    id=question_id[:8],
                    label=given.get("label") or choice,
                    key=given.get("decision_key") or "",
                    namespace=given.get("decision_namespace") or "",
                )
            )
        )
    print_notes(answer)
    return 0


def _write_refused(err: LoomError, needs_writer: str, namespace: str) -> int | None:
    """Exit 1 for a write refused on a question `task.get` has just read: a role refusal
    on its `namespace` that a retry cannot fix is the writer role the caller lacks there
    (`TEXT[needs_writer]`), and a question not found is gone since that read. None for any
    other refusal, such as a role refusal whose grant check could not run."""
    if err.code == AuthInsufficient.code and not err.retryable:
        _say(needs_writer, namespace=namespace)
        return EXIT_NEGATIVE
    if isinstance(err, NotFound):
        _say("no_such_question")
        return EXIT_NEGATIVE
    return None


def answer_refused(
    err: LoomError, question_id: str, namespace: str, repeated: Sequence[str]
) -> int:
    """Exit 1 with the sentence for a question already answered or dismissed, gone, or
    in a `namespace` the caller does not write. Any other refusal is the server's,
    exit 2."""
    if err.code == "QUESTION_ANSWERED":
        key, decided_in = err.detail.get("decision_key"), err.detail.get("decision_namespace")
        print(
            _escaped(f"Already answered: decision {key} in {decided_in}. ")
            + f"loom questions show {question_id[:8]}{session_tail(repeated)} prints the answer.",
            file=sys.stderr,
        )
        return EXIT_NEGATIVE
    if err.code == "QUESTION_DISMISSED":
        _say("was_dismissed")
        return EXIT_NEGATIVE
    if (code := _write_refused(err, "answer_needs_writer", namespace)) is not None:
        return code
    return refused(CMD, err)


async def _dismiss(args: argparse.Namespace, agent: Agent, fleet: Fleet) -> int:
    question_id = await resolve_question(agent, fleet, args.id)
    task = await _question_task(agent, question_id)
    namespace = str(task.get("namespace") or "")
    try:
        answer = await agent.questions.dismiss(question_id, reason=args.reason, namespace=namespace)
    except LoomError as e:
        if e.code == "TASK_TERMINAL":
            _say("closed", status=status_of(str(e.detail.get("state") or ""), {}, None))
            return EXIT_NEGATIVE
        if (code := _write_refused(e, "dismiss_needs_writer", namespace)) is not None:
            return code
        raise
    if args.json:
        _json(answer)
    else:
        print(TEXT["dismissed_now"].format(id=question_id[:8]))
    print_notes(answer)
    return 0


_ACTIONS: Mapping[str, Action] = {
    "list": _list,
    "show": _show,
    "answer": _answer,
    "dismiss": _dismiss,
}
