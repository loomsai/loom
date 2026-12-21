"""org.issuers.set / org.issuers.get / org.issuers.delete: wire models.

An org's admin registers the org's own end-user token issuer: a service in front of Loom
that signs a short-lived token per request for one of the org's users.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, field_validator

from server.core import claim_conditions

_ORG = "The org whose issuers these are: the caller's own."
# Printable ASCII, so its 1024 characters fit the primary key's index row.
_Issuer = Annotated[
    str,
    Field(
        min_length=1,
        max_length=1024,
        pattern=r"^[!-~]+$",
        description="The `iss` its tokens carry (printable ASCII, no spaces), compared exactly.",
    ),
]
# A claim name's own rule (printable ASCII, no space) is `claim_conditions.parse`'s.
_ClaimValue = Annotated[str, Field(min_length=1, max_length=claim_conditions.MAX_CHARS)]


class OrgIssuersSetInput(BaseModel):
    """Register or change one of the org's own end-user token issuers.

    Its signed tokens then act for the org's users. It needs the Postgres memory authority,
    and an org has at most 20 issuers. It refuses an issuer the deployment already accepts
    (Loom's own, a trusted or a platform end-user issuer) and a `jwks_url` that is not https
    at a public host. It cannot see another cell's issuers: behind a router a token of an
    issuer another cell accepts goes to that cell, so a row naming one verifies nothing. Its
    `required_claims`, at most 16, refuse a token the issuer signed for another application;
    a call that names any answers 503 `rollout_incomplete` until every replica runs a build
    that enforces them. A field left out keeps its stored value on a change, or takes its
    default on a create."""

    org: str = Field(description=_ORG)
    issuer: _Issuer
    jwks_url: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description=(
            "Where its signing keys are published (an https JWKS URL at a public host); "
            "required to create."
        ),
    )
    audiences: list[Annotated[str, Field(min_length=1, max_length=512)]] | None = Field(
        default=None,
        max_length=20,
        description=(
            "The `aud` values its tokens may carry; empty takes the deployment's audience, "
            "the default."
        ),
    )
    enabled: bool | None = Field(
        default=None,
        description="Whether its tokens are accepted; default true.",
    )
    required_claims: dict[str, _ClaimValue] | None = Field(
        default=None,
        max_length=claim_conditions.MAX_CONDITIONS,
        fail_fast=True,
        description=(
            "Claims every token of this issuer must carry, as claim name to the exact value or "
            f"a prefix ending in `*`, at most {claim_conditions.MAX_CONDITIONS}; omit to keep "
            "the stored conditions (none on a create), `{}` clears them."
        ),
    )

    @field_validator("required_claims")
    @classmethod
    def _conditions(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is not None:
            claim_conditions.parse(value, what="required_claims")
        return value


class OrgIssuer(BaseModel):
    issuer: str = Field(description="The `iss` its tokens carry, compared exactly.")
    jwks_url: str = Field(description="Where its signing keys are published.")
    audiences: list[str] = Field(
        description="The `aud` values its tokens may carry; empty takes the deployment's."
    )
    enabled: bool = Field(description="Whether its tokens are accepted.")
    version: int = Field(description="Raised by every change.")
    required_claims: dict[str, str] | None = Field(
        default_factory=dict,
        description=(
            "Claims every token of this issuer must carry: claim name to the exact value or a "
            "`prefix*`. Null when the stored conditions cannot be read: every token of the "
            "issuer is then refused until a set replaces them."
        ),
    )


class OrgIssuersOutput(BaseModel):
    org: str = Field(description="The org the issuers belong to.")
    issuers: list[OrgIssuer] = Field(description="The org's issuers.")
    takes_effect_within_s: float = Field(
        description="Seconds within which a change reaches every process."
    )


class OrgIssuersGetInput(BaseModel):
    """List the org's own end-user token issuers, enabled or not.

    It needs the Postgres memory authority."""

    org: str = Field(description=_ORG)


class OrgIssuersDeleteInput(BaseModel):
    """Remove one of the org's own end-user token issuers.

    Every process stops accepting its tokens within `takes_effect_within_s`. It needs the
    Postgres memory authority."""

    org: str = Field(description=_ORG)
    issuer: _Issuer


class OrgIssuersDeleteOutput(BaseModel):
    deleted: bool = Field(description="Whether the issuer was there.")
    takes_effect_within_s: float = Field(
        description="Seconds within which every process stops accepting its tokens."
    )
