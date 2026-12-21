"""org.scim.issue / org.scim.revoke handlers: an org's admin issues and revokes the org's
own SCIM token (`server.auth.org_scim_tokens`).

Under ClickHouse-only there is no table and both answer 503 ORG_REGISTRY_UNAVAILABLE, as the
org ops do where the deployment keeps no org; SCIM takes the cell's token there. The issue
refuses (409) without org hosts, and for an org this server serves no host for, such as one
whose name is reserved or is not a DNS label: a token is accepted on its org's host alone.
"""

from __future__ import annotations

from typing import Any

from server.auth import org_host, org_scim_tokens
from server.core import pg
from server.core.errors import OrgRegistryUnavailableError, PreconditionFailedError
from server.core.listed_names import quoted_name
from server.identity.api.models_org_scim import (
    OrgScimIssueInput,
    OrgScimIssueOutput,
    OrgScimRevokeInput,
    OrgScimRevokeOutput,
)
from server.identity.app.org_admin import one_org, own_authority


def _require_postgres() -> None:
    if not pg.enabled():
        raise OrgRegistryUnavailableError(
            "an org's own SCIM token needs LOOM_STORAGE_AUTHORITY=postgres; this deployment "
            "provisions people with the cell's LOOM_SCIM_TOKEN"
        )


async def handle_issue(input: OrgScimIssueInput) -> OrgScimIssueOutput:
    org = input.org
    one_org(org)
    own_authority(org)
    _require_postgres()
    if not org_host.suffix():
        raise PreconditionFailedError(
            "an org's own SCIM token is accepted on the org's host alone, and this deployment "
            "has no org hosts (LOOM_ORG_HOST_SUFFIX)"
        )
    if not org_host.serves(org):
        raise PreconditionFailedError(
            f"org {quoted_name(org)} has no org host on this server (a reserved name or one "
            "that is not a DNS label has none), and an org's own SCIM token is accepted on the "
            "org's host alone"
        )
    token, token_id = await org_scim_tokens.issue(org)
    return OrgScimIssueOutput(
        org=org, token=token, token_id=token_id, scim_url=f"{org_host.origin(org)}/scim/v2"
    )


async def handle_revoke(input: OrgScimRevokeInput) -> OrgScimRevokeOutput:
    org = input.org
    one_org(org)
    own_authority(org)
    _require_postgres()
    return OrgScimRevokeOutput(revoked=await org_scim_tokens.revoke(org, input.token_id))


def issue_audit_subject(input: OrgScimIssueInput, output: Any) -> dict[str, Any]:
    """What org.scim.issue's audit row records: the org and the token's id, never the
    token."""
    return {"org": input.org, "token_id": output["token_id"]}


def revoke_audit_subject(input: OrgScimRevokeInput, output: Any) -> dict[str, Any]:
    """What org.scim.revoke's audit row records: the org and the id it named, in clear as
    the issue's row records it, '' for every token of the org."""
    return {"org": input.org, "token_id": input.token_id}
