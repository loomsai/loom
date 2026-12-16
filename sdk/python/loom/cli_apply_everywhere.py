"""`loom memory apply-everywhere`: make a memory kept for one session, branch or person
apply everywhere, as a new version, or undo that.

  loom memory apply-everywhere test_policy_this_session --namespace team
  loom memory apply-everywhere "skip the slow tests" --namespace team
  loom memory apply-everywhere 6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11
  loom memory apply-everywhere --undo test_policy_this_session --namespace team

TARGET is a memory id, a key, or a phrase. A key names the namespace's memory under it; a
key live under several writers is refused with their ids. When no memory has the key
TARGET, it is a phrase, looked up among the namespace's scoped memories: the one memory
whose key or text holds it, else the one a search finds close to it. When memories under
several keys match, they are listed and nothing is changed. `--undo` takes a memory id or
a key and gives the memory back the scope its last apply-everywhere removed.

`--agent`, `--user-id` and `--session-id` narrow the lookup to one writer; each left out
matches any. Exit status: 0 applied, undone or already everywhere; 2 several memories
match and nothing was changed; 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from typing import Any

from loom.cli_curator import _line, _session, _session_options
from loom.cli_output import print_notes, printed_command, session_words
from loom.errors import Locked, NotFound, PreconditionFailed

OP = "memory.apply_everywhere"
# The tags that keep a memory to one scope; a list of any of them finds the candidates.
SCOPE_TAGS = ["scope:session", "scope:branch", "scope:person"]
# The most candidates a lookup reads, and the least similarity a search hit needs.
LIST_LIMIT = 20
SEARCH_TOP_K = 5
MIN_SIMILARITY = 0.5
VALUE_CHARS = 80

NEEDS_NAMESPACE = "a key or a phrase needs --namespace; a memory id does not"
NEWER_SERVER = f"This server does not have {OP}; it needs a newer server."


def add_parser(commands: Any) -> None:
    p = commands.add_parser(
        "apply-everywhere",
        help="make a memory kept for one session, branch or person apply everywhere, or undo that",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("target", nargs="?", metavar="TARGET", help="a memory id, key or phrase")
    target.add_argument(
        "--undo", metavar="TARGET", help="restore the scope of this memory id or key"
    )
    p.add_argument("--namespace", help="the namespace that holds it (not needed with an id)")
    p.add_argument("--agent", help="only memories this agent wrote (default: any)")
    p.add_argument("--user-id", help="only memories of this user (default: any)")
    p.add_argument("--session-id", help="only memories of this session (default: any)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


def _is_id(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def _scope_words(scope: object, branch: object = "") -> str:
    """Where a memory applies, as a line names it."""
    if scope == "session":
        return "session only"
    if scope == "branch":
        return f"branch {_line(branch)} only" if branch else "one branch only"
    if scope == "person":
        return "one person"
    return str(scope)


def _row_line(row: dict[str, Any]) -> str:
    """A candidate as the list prints it: a listed row carries its value, a search hit its
    excerpt."""
    value = row.get("value", row.get("content_excerpt"))
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return "  ".join(
        (
            f"  {_line(row.get('memory_key', ''))}",
            _scope_words(row.get("fact_scope"), row.get("fact_branch")),
            _line(text)[:VALUE_CHARS],
        )
    )


def _writer(args: argparse.Namespace, *, any_is: str) -> dict[str, str]:
    """The identity fields a lookup sends, each one not given as `any_is`."""
    return {
        "agent": args.agent or any_is,
        "user_id": args.user_id or any_is,
        "session_id": args.session_id or any_is,
    }


def _narrowed(args: argparse.Namespace) -> dict[str, str]:
    """The identity options given: a search reads a field left out as any writer."""
    return {k: v for k, v in _writer(args, any_is="").items() if v}


async def _candidates(agent: Any, args: argparse.Namespace, phrase: str) -> list[dict[str, Any]]:
    """The scoped memories a phrase names: the one listing that holds it, else the scoped
    search hits close to it, else everything the listing found."""
    scope = {"org": agent.org, "namespace": args.namespace}
    listed = await agent.transport.post(
        "/v1/memory.list",
        {
            **scope,
            **_writer(args, any_is="*"),
            "tags": SCOPE_TAGS,
            "contains": phrase,
            "limit": LIST_LIMIT,
        },
    )
    rows: list[dict[str, Any]] = listed.get("entries") or []
    if len(rows) == 1:
        return rows
    # The search stays in the named namespace: the op applies the hit's key there.
    found = await agent.transport.post(
        "/v1/memory.search",
        {
            **scope,
            **_narrowed(args),
            "query": phrase,
            "top_k": SEARCH_TOP_K,
            "namespace_scope": "this",
        },
    )
    hits = [
        h
        for h in found.get("results") or []
        if h.get("fact_scope", "everywhere") != "everywhere"
        and float(h.get("similarity") or 0.0) >= MIN_SIMILARITY
    ]
    return hits or rows


def _refused(e: PreconditionFailed | Locked, key: str) -> tuple[int, list[str]]:
    """What a 409 or a locked memory's 423 says, and the exit status: 2 for a key live
    under several writers."""
    detail = e.detail or {}
    if e.code == "AMBIGUOUS_KEY":
        candidates = detail.get("candidates") or []
        return 2, [
            f"{len(candidates)} memories are live under {key}; nothing was changed. "
            "Name one by id:",
            *(
                f"  {c.get('memory_id')}  agent {_line(c.get('agent', ''))}  "
                f"user {_line(c.get('user_id', ''))}  session {_line(c.get('session_id', ''))}"
                for c in candidates
            ),
        ]
    if e.code == "PRECONDITION_FAILED":
        return 1, [f"{key} changed since it was read; run the command again."]
    if e.code == "PINNED_CONFLICT":
        return 1, [
            f"{key} was not changed: it contradicts pinned memory "
            f"{detail.get('pinned_blocker_id', '')}. Edit or unpin that memory first."
        ]
    if e.code == "EXPIRED":
        return 1, [f"{key} has expired; nothing was changed."]
    return 1, [f"{key} was not changed: {_line(detail.get('message') or e)}"]


def _answered(answer: dict[str, Any], args: argparse.Namespace, key: str) -> list[str]:
    """The line the op's answer prints."""
    stored = str(answer.get("memory_key") or key)
    key = _line(stored)
    namespace = str(answer.get("namespace") or args.namespace)
    reason = answer.get("reason")
    branch = answer.get("fact_branch") or ""
    if answer.get("applied") and args.undo:
        return [f"Back to {_scope_words(answer.get('scope_after'), branch)}: {key}."]
    if answer.get("applied"):
        was = _scope_words(answer.get("scope_before"), branch)
        undo = ["loom", "memory", "apply-everywhere", "--undo", stored, "--namespace", namespace]
        return [
            f"Applies everywhere now: {key} (was {was}). "
            f"Undo: {printed_command(undo, session_words(args))}"
        ]
    if reason == "not_scoped":
        return [f"{key} already applies everywhere."]
    if reason == "nothing_to_undo":
        return [f"Nothing to undo for {key}: its last change was not an apply-everywhere."]
    if reason == "history_behind":
        return [f"The history of {key} is not caught up yet; try again in a few seconds."]
    return [_no_match(args.undo or args.target, args.namespace)]


def _no_match(target: str, namespace: str) -> str:
    where = f" in {namespace}" if namespace else ""
    return f'No memory matches "{_line(target)}"{where}.'


async def _apply(agent: Any, body: dict[str, Any]) -> dict[str, Any]:
    """The op's answer to `body`, each call under its own idempotency key."""
    answer: dict[str, Any] = await agent.transport.post(
        f"/v1/{OP}", body, f"apply-everywhere-{uuid.uuid4()}"
    )
    return answer


async def _run(args: argparse.Namespace, base_url: str | None) -> int:
    target: str = args.undo or args.target
    if not _is_id(target) and not args.namespace:
        raise ValueError(NEEDS_NAMESPACE)
    args.namespace = args.namespace or ""
    async with _session(args, base_url) as agent:
        body: dict[str, Any] = {"org": agent.org, "undo": bool(args.undo)}
        key = target
        if _is_id(target):
            body["memory_id"] = target
        else:
            # TARGET as a key, under any writer not named: the op refuses a key live under
            # several writers with their ids (409 AMBIGUOUS_KEY), and answers `not_scoped`
            # for one that applies everywhere already.
            body |= {"namespace": args.namespace, "memory_key": target}
            body |= _writer(args, any_is="")
        try:
            answer = await _apply(agent, body)
            if answer.get("reason") == "not_found" and "memory_key" in body and not args.undo:
                # No memory has the key TARGET: it is a phrase.
                rows = await _candidates(agent, args, target)
                if not rows:
                    print(_no_match(target, args.namespace))
                    return 1
                if len({r.get("memory_key") for r in rows}) > 1:
                    print(
                        f'{len(rows)} memories match "{_line(target)}"; nothing was changed. '
                        "Name one by key:"
                    )
                    print("\n".join(_row_line(r) for r in rows))
                    return 2
                # A listed row and a search hit carry no id: the op finds the row by its key,
                # under any writer for several rows (refused with their ids).
                row = rows[0]
                key = str(row["memory_key"])
                body["memory_key"] = key
                if len(rows) == 1:
                    # Its writer, and the hash a listed row carries (a search hit carries
                    # none: the op holds the head it read). A change since answers 409.
                    body |= {
                        "agent": row.get("agent", ""),
                        "user_id": row.get("user_id", ""),
                        "session_id": row.get("session_id", ""),
                        "if_match_sha256": row.get("content_sha256", ""),
                    }
                answer = await _apply(agent, body)
        except NotFound:
            print(NEWER_SERVER)
            return 1
        except (PreconditionFailed, Locked) as e:
            status, lines = _refused(e, _line(key))
            print("\n".join(lines))
            return status
    if args.json:
        print(json.dumps(answer, indent=2))
    else:
        print("\n".join(_answered(answer, args, key)))
        print_notes(answer)
    found = answer.get("applied") or answer.get("reason") == "not_scoped"
    return 0 if found else 1


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory apply-everywhere`; a request that fails otherwise raises, as every
    command's does."""
    return asyncio.run(_run(args, base_url))
