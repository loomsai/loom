"""The org and namespace a `loom` command acts in when its run names none: the token's, as
the server resolves them for MCP and the token mint (`GET /v1/me/default-namespace`), never
a claim's `*`. Every command that takes them from the token asks `take_identity`."""

from __future__ import annotations

import argparse
import contextlib
import sys
import weakref
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any

from loom.errors import AuthInsufficient, NotFound

if TYPE_CHECKING:
    from loom.agent import Agent
    from loom.token import TokenClaims

# The namespace a call with no token names: the stock single-user one. A server whose
# LOOM_DEFAULT_NAMESPACE names another serves its own there, which --namespace names.
NO_TOKEN = "local"

# The org each agent's code ops name (`code_org`), as `take_identity` resolved it.
_CODE_ORGS: weakref.WeakKeyDictionary[Agent, str] = weakref.WeakKeyDictionary()


async def take_identity(
    agent: Agent,
    cmd: str,
    *,
    org: str,
    namespace: str,
    defaults: bool = True,
    quiet: bool = False,
    fallback_org: str = "dev",
    plane: bool = False,
) -> None:
    """Set `agent.org`, and `agent.namespace` where the command `cmd` defaults it, for a
    run that names `org` and `namespace` ('' for none).

    The org is `org`, else the token's, else with no token `fallback_org`. A `*` or
    org-less token whose run names no org acts in the org the server answers for it, as
    MCP does, whatever namespace the run names, so one token never acts in two orgs. A
    command whose ops act in their plane's org (`plane`: a code op) sends such a token's
    call with no org instead, and the server takes the plane's (`LOOM_CODE_ORG`), as MCP
    does; `code_org` names that org for a command that also sends other ops.

    The namespace is `namespace`, else, when the command `defaults` one, the token's
    default: with no token `local`; with one, the namespace the server names for it in
    `agent.org`. With none (the token has no default, `agent.org` is not the answer's
    org, the server is older than the route and answers 404, or the token is one the
    route does not serve, such as an end user's, which it answers 403), "" after a line
    that says to pass --namespace: a call with "" names no namespace, which an op that
    needs one refuses. Any other refusal of the route is raised.

    A line on standard error, unless `quiet`, names the namespace defaulted and the org
    the server's answer moved the command to."""
    claims = agent.transport.token_claims()
    token_org = (claims.org if claims else None) or ""
    _CODE_ORGS[agent] = code = _plane_org(claims, org, fallback_org)
    agent.org = code if plane else (org or token_org or fallback_org)
    switches = claims is not None and not (org or plane) and token_org in ("", "*")
    await _take_default(
        agent, cmd, claims, asks=defaults and not namespace, switches=switches, quiet=quiet
    )


async def take_default_namespace(agent: Agent, cmd: str) -> None:
    """`agent.namespace` from the token's default in `agent.org`, and its line on standard
    error, as `take_identity` takes it: for a command that asks only once it uses it."""
    claims = agent.transport.token_claims()
    await _take_default(agent, cmd, claims, asks=True, switches=False, quiet=False)


def code_org(agent: Agent) -> str:
    """The org `agent`'s code ops name: its own, but '' for a `*` or org-less token whose
    run named no org, where its other calls act in the org the server answered for it
    (`take_identity`)."""
    return _CODE_ORGS.get(agent, agent.org)


@contextlib.asynccontextmanager
async def code_agent(args: argparse.Namespace, base_url: str | None) -> AsyncIterator[Agent]:
    """An agent with the stored session for code ops: in `--org`, else the code plane's org
    for the token (`take_identity` with `plane`), closed on the way out."""
    from loom.agent import Agent
    from loom.cli_declaration import agent_options

    agent = Agent(
        args.org or "", "", "loom-cli", base_url=base_url, profile=args.profile, **agent_options()
    )
    try:
        await take_identity(agent, "", org=args.org or "", namespace="", defaults=False, plane=True)
        yield agent
    finally:
        await agent.close()


def _plane_org(claims: TokenClaims | None, org: str, fallback_org: str) -> str:
    """The org a code op names: `org`, else with no token `fallback_org`, else the token's;
    '' for a `*` or org-less token, which the server answers in the plane's org
    (`LOOM_CODE_ORG`), as over MCP."""
    if org or claims is None:
        return org or fallback_org
    return "" if claims.org in (None, "", "*") else claims.org


async def _take_default(
    agent: Agent,
    cmd: str,
    claims: TokenClaims | None,
    *,
    asks: bool,
    switches: bool,
    quiet: bool,
) -> None:
    """`take_identity`'s namespace, and the org the server answers where it `switches`."""
    if claims is None:
        if asks:
            agent.namespace = NO_TOKEN
        return
    if not (asks or switches):
        return
    why = ""
    answer: Mapping[str, Any] = {}
    try:
        answer = await agent.account.default_namespace()
    except NotFound:  # a server older than the route
        why = "this server does not say where a call that names no namespace lands"
    except AuthInsufficient:  # a token the route does not serve, such as an end user's
        why = "this token may not ask the server for its default namespace"
    answered = str(answer.get("org") or "")
    switched = switches and bool(answered) and answered != agent.org
    if switched:
        agent.org = answered
    moved = f"org {answered}, this token's; " if switched else ""
    if asks:
        agent.namespace = str(answer.get("namespace") or "") if answered == agent.org else ""
    if quiet:
        return
    if not asks:
        if switched:
            _say(f"{cmd}: org {answered}, this token's (--org names another)")
    elif agent.namespace:
        default = f"namespace {agent.namespace}, this token's default (--namespace names another)"
        _say(f"{cmd}: {moved}{default}")
    else:
        _say(f"{cmd}: {moved}{why or _no_default(answer, answered, agent.org)}; pass --namespace")


def command_name(args: argparse.Namespace) -> str:
    """`loom <command> <action>` as the run named them, for a line the command prints."""
    words = ("loom", getattr(args, "cmd", None), getattr(args, "action", None))
    return " ".join(word for word in words if isinstance(word, str) and word)


def _no_default(answer: Mapping[str, Any], org: str, asked: str) -> str:
    """Why the command has no namespace to default to."""
    if not org:
        return "the server names no org for this token"
    if org != asked:
        return f"this token's default namespace is in org {org}, not {asked}"
    readable = [str(ns) for ns in answer.get("readable") or []]
    if readable:
        return f"this token has no default namespace (it reads {', '.join(readable)})"
    return f"this token has no default namespace and reads none in {org}"


def _say(text: str) -> None:
    """`text` on one line of standard error: a name the server sent is shown with every
    character that is not printable escaped."""
    print("".join(c if c.isprintable() else repr(c)[1:-1] for c in text), file=sys.stderr)
