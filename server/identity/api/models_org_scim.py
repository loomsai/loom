"""org.scim.issue / org.scim.revoke: wire models.

An org's admin issues the org's own SCIM token, which its identity provider presents on the
org's host to provision and deprovision the org's people, and revokes it. The token is
answered once and stored only as its id.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

_ORG = "The org whose SCIM tokens these are: the caller's own."


class OrgScimIssueInput(BaseModel):
    org: str = Field(description=_ORG)


class OrgScimIssueOutput(BaseModel):
    org: str = Field(description="The org the token provisions people of.")
    token: str = Field(
        repr=False,
        description=(
            "The bearer token the org's identity provider sends; answered only here, never again."
        ),
    )
    token_id: str = Field(description="The token's id, which org.scim.revoke takes.")
    scim_url: str = Field(
        description="The SCIM base URL on the org's host, where alone the token is accepted."
    )


class OrgScimRevokeInput(BaseModel):
    org: str = Field(description=_ORG)
    token_id: str = Field(
        default="",
        max_length=64,
        pattern="^([0-9a-f]{64})?$",
        description="The token to revoke, as org.scim.issue answered it; empty revokes all.",
    )


class OrgScimRevokeOutput(BaseModel):
    revoked: int = Field(description="How many live tokens this call revoked.")
