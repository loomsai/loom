"""org.sso.set / org.sso.get / org.sso.delete: wire models.

An org's admin connects the org's own OIDC identity provider; its people then sign in
through it on the org's host. The client secret is taken, never answered.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from server.operations.base import CREDENTIAL

_ID = "The connection's id, as org.sso.set answered it."
_ORG = "The org whose connections these are: the caller's own."


class OrgSsoSetInput(BaseModel):
    """A field left out keeps its stored value on a change, or takes its default on a create."""

    org: str = Field(description=_ORG)
    connection_id: str = Field(
        default="",
        max_length=64,
        description="The connection to change; empty creates one.",
    )
    issuer: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description=(
            "The identity provider's issuer URL (https, at a public host), whose "
            "/.well-known/openid-configuration must name the same issuer; required to create."
        ),
    )
    client_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description="The client id registered at the provider; required to create.",
    )
    client_secret: str = Field(
        default="",
        max_length=4096,
        repr=False,
        description="The client's secret; required to create, empty keeps the stored one.",
        json_schema_extra=CREDENTIAL,
    )
    email_domains: list[str] | None = Field(
        default=None,
        max_length=100,
        description=(
            "Domains a first sign-in's verified email must be at to get an account; empty "
            "admits every domain, the default."
        ),
    )
    jit_role: Literal["viewer", "writer"] | None = Field(
        default=None,
        description="The role a sign-in through the connection carries; default writer.",
    )
    admin_group: str | None = Field(
        default=None,
        max_length=256,
        description=(
            "The provider group (an exact `groups` entry) whose members sign in as the "
            "org's admin; an enabled connection needs one."
        ),
    )
    enabled: bool | None = Field(
        default=None,
        description=(
            "Whether the connection signs the org's people in; default true, at most one "
            "is enabled."
        ),
    )


class OrgSsoConnection(BaseModel):
    connection_id: str = Field(description=_ID)
    issuer: str = Field(description="The identity provider's issuer URL.")
    client_id: str = Field(description="The client id registered at the provider.")
    email_domains: list[str] = Field(description="Domains a first sign-in must be at.")
    jit_role: str = Field(description="The role a sign-in carries without the admin group.")
    admin_group: str = Field(description="The group whose members sign in as org admin.")
    enabled: bool = Field(description="Whether the connection is enabled.")
    version: int = Field(description="Raised by every change.")
    serving: bool = Field(
        description="Whether it signs people in now: enabled, and connections serve here."
    )
    not_serving_reason: str = Field(
        description="Why an enabled connection does not sign people in here; empty when it does."
    )


class OrgSsoOutput(BaseModel):
    org: str = Field(description="The org the connections belong to.")
    connections: list[OrgSsoConnection] = Field(description="The org's connections.")
    takes_effect_within_s: float = Field(
        description="Seconds within which a change reaches every process."
    )


class OrgSsoSetOutput(OrgSsoOutput):
    connection_id: str = Field(description="The connection this call created or changed.")


class OrgSsoGetInput(BaseModel):
    org: str = Field(description=_ORG)


class OrgSsoDeleteInput(BaseModel):
    org: str = Field(description=_ORG)
    connection_id: str = Field(min_length=1, max_length=64, description=_ID)


class OrgSsoDeleteOutput(BaseModel):
    deleted: bool = Field(description="Whether the connection was there.")
    takes_effect_within_s: float = Field(
        description="Seconds within which every process stops using it."
    )
