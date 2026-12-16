"""org.domain.add / org.domain.verify / org.domain.list / org.domain.remove: wire models.

An org's admin proves the org holds a mail domain by publishing a TXT record; under
`oidc_jit_org_mode=personal` a first platform sign-in at that domain then joins the org.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

_ORG = "The org whose domain this is: the caller's own."
_DOMAIN = "A mail domain, such as example.com; an internationalized one is taken too."
_NORMALIZED = "The domain as stored: lowercase, its IDNA ASCII form, no trailing dot."


class OrgDomainAddInput(BaseModel):
    """Answer the DNS TXT record that proves the org holds a mail domain; nothing is
    stored."""

    org: str = Field(description=_ORG)
    domain: str = Field(min_length=1, max_length=256, description=_DOMAIN)


class OrgDomainAddOutput(BaseModel):
    org: str
    domain: str = Field(description=_NORMALIZED)
    txt_name: str = Field(description="The DNS name to publish the TXT record at.")
    txt_value: str = Field(
        description="The TXT record's value; then call org.domain.verify with the same domain."
    )


class OrgDomainVerifyInput(BaseModel):
    """Record that the org holds a mail domain once DNS serves the TXT record org.domain.add
    answered; a first sign-in at the domain then joins the org."""

    org: str = Field(description=_ORG)
    domain: str = Field(min_length=1, max_length=256, description=_DOMAIN)


class OrgDomainVerifyOutput(BaseModel):
    org: str
    domain: str = Field(description=_NORMALIZED)
    verified_at: str = Field(description="When the org's claim of the domain was recorded.")


class OrgDomainListInput(BaseModel):
    """List the mail domains the org verified, each with when it was verified."""

    org: str = Field(description="The org whose verified domains to list: the caller's own.")


class OrgDomain(BaseModel):
    domain: str = Field(description=_NORMALIZED)
    verified_at: str = Field(description="When the org's claim of the domain was recorded.")


class OrgDomainListOutput(BaseModel):
    org: str
    domains: list[OrgDomain] = Field(description="The org's verified domains, by name.")


class OrgDomainRemoveInput(BaseModel):
    """Release a mail domain the org verified: new sign-ins at it stop joining the org, and
    no account is removed."""

    org: str = Field(description=_ORG)
    domain: str = Field(min_length=1, max_length=256, description=_DOMAIN)


class OrgDomainRemoveOutput(BaseModel):
    org: str
    domain: str = Field(description=_NORMALIZED)
    removed: bool = Field(description="Whether the org held the domain.")
