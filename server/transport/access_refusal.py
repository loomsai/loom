"""A refusal on a code or tracker index says how to get in.

A bare role-check failure ("principal … cannot access 'acme/code-myrepo'") says neither
what to do nor that every other connection and code tool will refuse the same way, so a
model keeps retrying. This module shapes that refusal: one line naming the principal, the
index, and the ways in, plus `retry: false` so a model (or the plugin) stops. Its `code`
is the role refusal's on both transports (`AUTH_INSUFFICIENT`); `reason: NO_REPO_ACCESS`
names the cause, beside the `namespace` it was refused on when it can be listed. The field
follows the namespace alone, so it is present, with the namespace as sent, also where the
text writes `(name not shown)` for the pair or for the quoted namespace. HTTP carries the
same fields in its 403 detail (`reason_fields`); there, when the check itself could not
run, the reason is `ACCESS_UNVERIFIED` and `retry` is true. Over MCP the refusal is the
same either way. `retry` and the error envelope's `retryable` agree; a client may read
either.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from server.auth.authz import unwielded_note
from server.core.errors import AuthInsufficientError, unverified_class
from server.core.listed_names import quoted_name, quoted_scope, shown_name
from server.core.naming import RESERVED_REFUSED, is_reserved_name

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims

NO_REPO_ACCESS = "NO_REPO_ACCESS"
# The check itself could not run (a grant could not be read): the caller may hold access.
ACCESS_UNVERIFIED = "ACCESS_UNVERIFIED"
_PLANE_TOOLS = ("loom_code_", "loom_tracker_")
_PLANE_OPS = ("code.", "tracker.")


def is_plane_tool(tool_name: str) -> bool:
    return str(tool_name or "").startswith(_PLANE_TOOLS)


def is_plane_op(op_name: str) -> bool:
    return str(op_name or "").startswith(_PLANE_OPS)


def _ways_in(subject: str, namespace: str) -> str:
    if subject.startswith("sa:agent-"):
        return (
            "this is the machine's self-signup token, which has no grants of its own: claim "
            "the namespace in the dashboard with the code in ~/.loom/claim-*.txt so it acts "
            "as you, or "
            "save a token for your user (`loom mint-token --save`)"
        )
    # One sentence for both planes: the refusal cannot read whether the index is a
    # repository's or a tracker namespace's.
    return (
        f"request access to {quoted_name(namespace)} from the dashboard's Repositories page (for a "
        "tracker namespace, search its exact name on the Namespaces in your org page), "
        "or ask its admin for a grant"
    )


def refusal(
    auth: AuthorizationClaims | None, org: str, namespace: str, *, noted: bool
) -> dict[str, Any]:
    """The structured body of a code/tracker access refusal over MCP, made in place of the
    gate's message. It is the same whether or not the check ran: a restricted code
    namespace is refused before the grant read that fails, so a different answer would tell
    it from one that does not exist. `noted`: the refusal says why a `platform_admin` the
    token holds counts as writer (`authz.wielding_admits`, which tells no namespace's kind
    to a caller that cannot read it). A mirror's or a code store's name, which no grant
    admits, keeps the gate's reason and gets no way in."""
    subject = auth.subject if auth is not None else ""
    where = quoted_scope(org, namespace) if org else quoted_name(namespace)
    if is_reserved_name(namespace):
        msg = RESERVED_REFUSED
    else:
        msg = (
            f"No access: {quoted_name(subject) if subject else 'this token'} cannot read the "
            f"index {where}. Every "
            f"code/tracker tool on it, on any Loom connection using this credential, will "
            f"refuse the same way — do not retry; fall back to local grep/Read. To get access: "
            f"{_ways_in(subject, namespace)}."
        )
    return {
        "error": unwielded_note(msg, noted, auth),
        "code": AuthInsufficientError.code,
        **reason_fields(namespace),
    }


def reason_fields(namespace: str, *, unverified: bool = False) -> dict[str, Any]:
    """What a code/tracker index refusal adds to the role refusal, on MCP and
    HTTP alike: the cause, the namespace when it can be listed (`shown_name`), and
    whether retrying can help (only when the check could not run)."""
    reason = ACCESS_UNVERIFIED if unverified else NO_REPO_ACCESS
    fields: dict[str, Any] = {"reason": reason}
    if shown_name(namespace) is not None:
        fields["namespace"] = namespace
    fields["retry"] = unverified
    return {**fields, **unverified_class("AUTH_INSUFFICIENT", unverified)}


def mcp_result(body: dict[str, Any]) -> dict[str, Any]:
    """The MCP tool result for a refusal body (isError, text = the message)."""
    return {
        "content": [{"type": "text", "text": body["error"]}],
        "isError": True,
        "structuredContent": body,
    }
