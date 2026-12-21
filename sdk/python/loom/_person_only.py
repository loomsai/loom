"""The acts only a person takes, which `loom call` and `loom namespace set` send only from
a person's terminal.

The server refuses them to agent tokens and over MCP whatever a client does. A shell an
agent runs can hold a person's stored session, though, and a call from it would be the
person's: so the CLI asks on a terminal before it sends one, and without a terminal it
sends nothing and exits 2.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from loom.cli_docs import confirm_on_terminal, line, on_terminal, warn

# An op only a person calls, with what it does.
PERSON_ONLY_OPS: Mapping[str, str] = {
    "collection.document_rules_set": "it changes a collection's document rules",
    "knowledge.draft_decide": "it publishes or rejects an agent's document draft",
}
# The fields only a person sends, by op.
PERSON_ONLY_FIELDS: Mapping[str, tuple[str, ...]] = {
    "knowledge.update_metadata": ("protected", "hidden_visible"),
    "namespace.register": ("protected_prefixes", "document_review", "classification"),
}
LIMIT_TEXT = (
    "Loom tells a person from an agent by token kind only: sign-in, loom login and "
    "--user-token tokens are people; Standard and My coding agent tokens are agents. An "
    "agent that can run commands as you (a shell holding your loom login session) acts as "
    "you, and review does not stop it. Give agents their own tokens."
)
SINGLE_USER_TEXT = (
    "On this single-user server, protection and Agent drafts hold against MCP calls only."
)
PROMPT = "{cmd}: {reason}. Send it as you? [y/N] "
# For an act that cannot be undone: the person types a name instead of y.
TYPED_PROMPT = "{cmd}: {reason}. Type {typed} to send it as you: "
# The ops that record the client a person decided from.
CHANNEL_OPS = frozenset(
    {"collection.document_rules_set", "knowledge.update_metadata", "knowledge.draft_decide"}
)


def person_only_reason(op: str, body: Mapping[str, Any]) -> str:
    """What the call does that only a person does; '' when nothing."""
    if op in PERSON_ONLY_OPS:
        return PERSON_ONLY_OPS[op]
    sent = [f for f in PERSON_ONLY_FIELDS.get(op, ()) if body.get(f) is not None]
    return f"it sets {', '.join(sent)}" if sent else ""


async def agent_would_be_refused(agent: Any, org: str, namespace: str, source_uri: str) -> bool:
    """Whether the server refuses an agent's change of the document: a person protected
    it, a protected prefix covers it, or Agent drafts holds in its namespace. Asked
    before a confirm, which a person's session would otherwise send past the review."""
    body = {"org": org, "namespace": namespace, "source_uri": source_uri}
    # one line of text: only the answer's `protected` is read
    got = await agent.call("knowledge.get", {**body, "lines": {"start": 1, "end": 1}})
    if got.get("protected"):
        return True
    space = await agent.call("namespace.get", {"org": org, "namespace": namespace})
    rules = space.get("document_rules") or {}
    return str(rules.get("document_review") or "off") != "off"


async def refusal_reason(agent: Any, op: str, body: Mapping[str, Any]) -> str:
    """Why the call needs a person's terminal; '' when it does not."""
    if reason := person_only_reason(op, body):
        return reason
    if op == "knowledge.update_metadata" and body.get("confirm") and body.get("source_uri"):
        org = str(body.get("org") or agent.org)
        namespace = str(body.get("namespace") or agent.namespace)
        if await agent_would_be_refused(agent, org, namespace, str(body["source_uri"])):
            return "it confirms a document an agent may not change"
    return ""


def from_cli(op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The body, stating the CLI as the client when the op records one and the body
    names none."""
    if op in CHANNEL_OPS and "client_channel" not in body:
        return {**body, "client_channel": "cli"}
    return body


def op_of_path(method: str, path: str) -> str:
    """The op a `loom call` /path target calls: `<op>` for a POST to `/v1/<op>`, which the
    server serves as the op; '' for any other route."""
    route = urlsplit(path).path
    return route.removeprefix("/v1/") if method == "POST" and route.startswith("/v1/") else ""


async def checked(
    agent: Any, op: str, body: dict[str, Any] | None, *, tokenless: bool
) -> dict[str, Any] | None:
    """`body` as `loom call` sends it to `op`: as given, unless it is a person's act
    (`refusal_reason`), which goes only once the person at the terminal agrees
    (`require_terminal`), naming the CLI as its client (`from_cli`)."""
    reason = await refusal_reason(agent, op, body or {})
    if not reason:
        return body
    require_terminal(f"loom call {op}", reason, tokenless=tokenless)
    return from_cli(op, body or {})


def require_terminal(
    cmd: str, reason: str, *, tokenless: bool, typed: str = "", lines: Sequence[str] = ()
) -> None:
    """Ask the person at the terminal before `cmd` sends a person's act, and stop unless
    they say yes: exit 2 without a terminal (it says who must run the command), 1 on a
    no. With `typed` the act cannot be undone: `lines` say what it does, and only typing
    `typed` exactly says yes. Nothing is sent on a refusal."""
    if not on_terminal():
        warn("cli.no_terminal", cmd=f"{cmd} ({reason})")
        raise SystemExit(2)
    print(LIMIT_TEXT, file=sys.stderr)
    if tokenless:
        print(SINGLE_USER_TEXT, file=sys.stderr)
    for text in lines:
        print(line(text, out=sys.stderr), file=sys.stderr)
    agreed = (
        _typed_on_terminal(TYPED_PROMPT.format(cmd=cmd, reason=reason, typed=typed), typed)
        if typed
        else confirm_on_terminal(PROMPT.format(cmd=cmd, reason=reason))
    )
    if not agreed:
        warn("cli.declined")
        raise SystemExit(1)


def _typed_on_terminal(prompt: str, typed: str) -> bool:
    """Whether the person at the terminal typed `typed` exactly."""
    try:
        return input(line(prompt)).strip() == typed
    except EOFError:
        return False
